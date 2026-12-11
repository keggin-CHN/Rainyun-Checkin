import io
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass

import cv2
import ddddocr
import requests
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

from config import (
    APP_BASE_URL,
    APP_VERSION,
    CAPTCHA_RETRY_LIMIT,
    COOKIE_FILE,
    DOWNLOAD_MAX_RETRIES,
    DOWNLOAD_RETRY_DELAY,
    DOWNLOAD_TIMEOUT,
    POINTS_TO_CNY_RATE,
)

import ICR

# 自定义异常：验证码处理过程中可重试的错误
class CaptchaRetryableError(Exception):
    """可重试的验证码处理错误（如下载失败、网络问题等）"""
    pass

try:
    from notify import send
    print("✅ 通知模块加载成功")
except Exception as e:
    print(f"⚠️ 通知模块加载失败：{e}")

    def send(title, content):
        pass

# 创建一个内存缓冲区，用于存储所有日志
log_capture_string = io.StringIO()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
# 配置 logger
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

#输出到字符串 (新增功能)
string_handler = logging.StreamHandler(log_capture_string)
string_handler.setFormatter(formatter)
logger.addHandler(string_handler)

@dataclass
class RuntimeContext:
    driver: WebDriver
    wait: WebDriverWait
    ocr: ddddocr.DdddOcr
    det: ddddocr.DdddOcr
    temp_dir: str


XPATH_CONFIG = {
    "LOGIN_BTN": "//button[@type='submit' and contains(., '登') and contains(., '录')]",
    "LOGIN_BTN_FALLBACK": '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button',
    # “每日签到”卡片根节点
    "SIGN_IN_CARD": "//div[contains(@class, 'card') and .//*[contains(concat(' ', normalize-space(@class), ' '), ' card-header ') and .//span[contains(normalize-space(.), '每日签到')]]]",
    # “每日签到”卡片头部（只在该模块内读取状态文案，避免其他任务卡片的“已完成”导致误判）
    "SIGN_IN_HEADER": "//*[contains(concat(' ', normalize-space(@class), ' '), ' card-header ') and .//span[contains(normalize-space(.), '每日签到')]]",
    "SIGN_IN_HEADER_FALLBACK": "//span[contains(normalize-space(.), '每日签到')]/ancestor::div[1]",
    # 新版每日签到卡片头本身是打开签到弹窗的按钮。
    "SIGN_IN_BTN": "//button[contains(concat(' ', normalize-space(@class), ' '), ' daily-check-in-task ') and .//span[contains(normalize-space(.), '每日签到')]]",
    # 兼容旧版卡片中独立的领取/完成/签到操作节点。
    "SIGN_IN_BTN_LEGACY": "//*[contains(concat(' ', normalize-space(@class), ' '), ' card-header ') and .//span[contains(normalize-space(.), '每日签到')]]//*[contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')][not(.//*[contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')])]",
    "SIGN_IN_BTN_FALLBACK": "//span[contains(normalize-space(.), '每日签到')]/ancestor::div[1]//*[contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')][not(.//*[contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')])]",
    # 新版“每日签到”弹窗面板（BModal 渲染到 body 的签到组件根节点，class 精确为 daily-check-in）
    "DAILY_SIGN_MODAL": "//div[contains(concat(' ', normalize-space(@class), ' '), ' daily-check-in ')]",
    # 页面新版优先通过积分语义定位，旧 XPath 仅作为最后兼容项。
    "POINTS_BY_LABEL": "//*[contains(normalize-space(.), '剩余积分') or contains(normalize-space(.), '当前积分') or contains(normalize-space(.), '积分余额')]/ancestor::*[self::div or self::section][1]//h3",
    "POINTS_HEADER": '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3',
}

DAILY_SIGN_CLAIM_TEXTS = ("领取奖励", "去完成", "去签到")
CAPTCHA_IFRAME_XPATH = "//iframe[contains(@id, 'tcaptcha_iframe') or contains(@src, 'tcaptcha')]"
# 新版“每日签到”弹窗内可点击的奖励按钮（优先 500 积分），由前端 DailyCheckIn 组件渲染。
DAILY_SIGN_REWARD_BTN_XPATH = "//div[contains(concat(' ', normalize-space(@class), ' '), ' daily-check-in ')]//button[contains(concat(' ', normalize-space(@class), ' '), ' daily-check-in__reward ')]"
SIGN_DIALOG_XPATH = "//*[@role='dialog' or contains(@class, 'el-dialog') or contains(@class, 'ant-modal') or contains(@class, 'modal') or contains(@class, 'popup') or contains(@class, 'dialog')]"
SIGN_DIALOG_ACTION_XPATH = ".//*[self::a or self::button or self::span][normalize-space(.)='去签到' or normalize-space(.)='立即签到' or normalize-space(.)='开始签到' or normalize-space(.)='签到'][not(.//*[self::a or self::button or self::span][normalize-space(.)='去签到' or normalize-space(.)='立即签到' or normalize-space(.)='开始签到' or normalize-space(.)='签到'])]"
# 只在“每日签到”模块范围内匹配这些完成态文案，绝不扫描整个 page_source
DAILY_SIGN_DONE_PATTERNS = ("已完成", "已领取", "已签到", "明日再来")
# 2026-12-10 站点改版：签到前必须同时绑定手机号与微信。未绑定时卡片徽标为「需绑定」，
# 弹窗内提示「签到前请先绑定手机号/微信/手机号和微信」，奖励按钮 disabled、任务 Status≠1。
DAILY_SIGN_BIND_REQUIRED_PATTERNS = ("需绑定", "签到前请先绑定", "签到前需完成绑定")


def build_app_url(path: str) -> str:
    return f"{APP_BASE_URL}/{path.lstrip('/')}"


def temp_path(ctx: RuntimeContext, filename: str) -> str:
    return os.path.join(ctx.temp_dir, filename)


def clear_temp_dir(temp_dir: str) -> None:
    if not os.path.exists(temp_dir):
        return
    for filename in os.listdir(temp_dir):
        file_path = os.path.join(temp_dir, filename)
        if os.path.isfile(file_path) or os.path.islink(file_path):
            os.remove(file_path)


def dismiss_modal_confirm(driver: WebDriver, wait_seconds: float = 2.0) -> bool:
    """关闭页面可能弹出的确认弹窗（若有）"""
    try:
        modal_wait = WebDriverWait(driver, wait_seconds, poll_frequency=0.3)
        confirm = modal_wait.until(
            EC.element_to_be_clickable(
                (By.XPATH, "//footer[contains(@id,'modal') and contains(@id,'footer')]//button[contains(normalize-space(.), '确认')]")
            )
        )
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", confirm)
        except Exception:
            pass
        time.sleep(0.2)
        confirm.click()
        logger.info("已关闭页面确认弹窗")
        time.sleep(0.5)
        return True
    except Exception:
        return False


def ensure_page_active(driver: WebDriver, stage: str = "") -> dict:
    """把窗口带到前台并记录可见性。

    Cap.js 的 behavior 采集依赖 document.visibilityState 和 IntersectionObserver：
    Xvfb 下窗口若被判为隐藏，trace 里 hid=1、vis=-1，两个 strong flag 直接把行为判为
    automated。这里尽量唤醒窗口，并把状态打进日志便于复盘。
    """
    try:
        driver.execute_cdp_cmd("Page.bringToFront", {})
    except Exception:
        pass
    try:
        driver.execute_cdp_cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})
    except Exception:
        pass
    try:
        info = driver.execute_script(
            "return {vis: document.visibilityState, hidden: document.hidden,"
            " focus: document.hasFocus(), outer: [outerWidth, outerHeight],"
            " inner: [innerWidth, innerHeight]};")
    except Exception as e:
        info = {"error": str(e)}
    logger.info(f"[visibility:{stage}] {info}")
    return info


def do_login(ctx: RuntimeContext, user: str, pwd: str) -> bool:
    """执行登录流程（支持失败自动重试）"""
    logger.info("发起登录请求")
    ctx.driver.get(build_app_url("/auth/login"))
    for attempt in range(1, 3):
        try:
            username = ctx.wait.until(EC.visibility_of_element_located((By.NAME, 'login-field')))
            password = ctx.wait.until(EC.visibility_of_element_located((By.NAME, 'login-password')))
            try:
                login_button = ctx.wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_CONFIG["LOGIN_BTN"])))
            except TimeoutException:
                login_button = ctx.wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_CONFIG["LOGIN_BTN_FALLBACK"])))
            username.clear()
            password.clear()
            username.send_keys(user)
            password.send_keys(pwd)
            login_button.click()
        except TimeoutException:
            logger.error("页面加载超时，请尝试延长超时时间或切换到国内网络环境！")
            return False

        try:
            switch_to_visible_captcha_frame(ctx.driver, 8 if attempt > 1 else 15)
            logger.warning("触发验证码！")
            if not process_captcha(ctx):
                logger.error("登录验证码识别失败")
                return False
        except TimeoutException:
            logger.info("未触发验证码")
        finally:
            ctx.driver.switch_to.default_content()

        time.sleep(2)  # 给页面一点点缓冲时间
        try:
            redirect_wait = WebDriverWait(ctx.driver, 20, poll_frequency=0.5)
            redirect_wait.until(EC.url_contains("dashboard"))
            logger.info("登录成功！")
            dismiss_modal_confirm(ctx.driver, 2.0)
            return True
        except TimeoutException:
            current_url = ctx.driver.current_url
            if attempt < 2 and "/auth/login" in current_url:
                logger.warning(f"第 {attempt} 次登录后仍停留在登录页，自动重试一次。当前 URL: {current_url}")
                continue
            logger.error(f"登录超时或失败！当前 URL: {current_url}")
            return False
    return False


def init_selenium(debug: bool, linux: bool) -> WebDriver:
    ops = Options()
    ops.add_argument("--no-sandbox")
    ops.add_argument("--window-size=1920,1080")
    # 反自动化检测：去掉 Chrome 的「正受自动化软件控制」痕迹。
    # 注意：不再伪造 UA！之前硬编码 Chrome/131 UA 与真实引擎(158+)不匹配，
    # UA 版本 vs JS 特征(navigator.userAgentData / chrome 对象)不一致正是腾讯防水墙
    # 判定自动化的经典特征（会话表现为「人机验证失败」橙框、不下发挑战 iframe）。
    # headful 真实渲染下用浏览器自己的 UA 最稳。
    ops.add_experimental_option("excludeSwitches", ["enable-automation"])
    ops.add_experimental_option("useAutomationExtension", False)
    # 2026-12-11：雨云 Cap.js 升级后启用 instrumentation 风控，detectAutomation 的
    # `webdriver_true` 是 gating 检查——ChromeDriver 默认令 navigator.webdriver=true，
    # 会让 challenge 直接返回 instr_blocked（automated_browser）。这个开关让浏览器
    # 根本不设置该标志（属性仍存在且为 false，避免触发 webdriver_stripped 检查）。
    ops.add_argument("--disable-blink-features=AutomationControlled")
    # Cap.js behavior（bh）会读 visibilityState / outerHeight 和 IntersectionObserver：
    # Xvfb 下窗口可能被判为「隐藏」→ hid=1、IO 不回调 → 行为评分直接判自动化。
    # 这几个开关阻止 Chrome 后台化/遮挡降级，尽量让页面保持活跃渲染。
    ops.add_argument("--disable-backgrounding-occluded-windows")
    ops.add_argument("--disable-renderer-backgrounding")
    ops.add_argument("--disable-background-timer-throttling")
    ops.add_argument("--disable-features=CalculateNativeWinOcclusion")
    if debug:
        ops.add_experimental_option("detach", True)
    if linux:
        # 关键：必须用 Xvfb 提供虚拟显示，让 Chrome 以「真实(headful)」模式渲染。
        # 实测：headless(旧/新)下，雨云前端检测到无头特征，根本不下发腾讯防水墙 SDK
        # （typeof TencentCaptcha === undefined、页面无 captcha script），验证码 iframe 永不弹出，
        # 签到请求被服务端 403。只有真实渲染环境(headful，哪怕是 Xvfb 虚拟屏)前端才会注入 SDK。
        # 因此这里不再用 --headless，改为 headful + Xvfb(DISPLAY 由 CI 设好)。
        # 保留 --no-sandbox / --window-size；去掉 --headless。
        ops.add_argument("--disable-gpu")
        ops.add_argument("--disable-dev-shm-usage")
        # 设置 Chromium 二进制路径（支持 ARM 和 AMD64）
        chrome_bin = os.environ.get("CHROME_BIN")
        if chrome_bin and os.path.exists(chrome_bin):
            ops.binary_location = chrome_bin
        # 容器环境使用系统 chromedriver
        chromedriver_path = os.environ.get("CHROMEDRIVER_PATH", "/usr/local/share/chromedriver-linux64/chromedriver")
        if os.path.exists(chromedriver_path):
            driver = webdriver.Chrome(service=Service(chromedriver_path), options=ops)
        else:
            driver = webdriver.Chrome(service=Service("./chromedriver"), options=ops)
    else:
        # Windows 本机：默认用 Edge（Windows 自带，实测能过腾讯验证）；
        # Selenium Manager 自动下载/匹配 msedgedriver，无需手动装驱动。
        from selenium.webdriver.edge.options import Options as EdgeOptions
        edge_ops = EdgeOptions()
        edge_ops.add_argument("--no-sandbox")
        edge_ops.add_argument("--window-size=1920,1080")
        edge_ops.add_argument("--disable-blink-features=AutomationControlled")
        edge_ops.add_argument("--disable-backgrounding-occluded-windows")
        edge_ops.add_argument("--disable-renderer-backgrounding")
        edge_ops.add_argument("--disable-background-timer-throttling")
        edge_ops.add_experimental_option("excludeSwitches", ["enable-automation"])
        edge_ops.add_experimental_option("useAutomationExtension", False)
        # 诊断模式：启用性能日志（含 Web Worker 网络请求）
        if os.environ.get("RAINYUN_API_HOOK") == "1":
            edge_ops.set_capability("ms:loggingPrefs", {"performance": "ALL", "browser": "ALL"})
        try:
            driver = webdriver.Edge(options=edge_ops)
        except Exception as e:
            logger.warning(f"Edge 启动失败，改用 Chrome: {e}")
            driver = webdriver.Chrome(options=ops)
    driver.set_window_size(1920, 1080)
    logger.info(f"浏览器窗口尺寸: {driver.get_window_size()}")
    # 指纹诊断：Cap.js instrumentation 的 gating 项（webdriver / 屏幕、视口尺寸）若有异常，
    # 下一次失败时能直接从日志定位，不用再猜。
    try:
        fp = driver.execute_script(
            "return {wd: navigator.webdriver, chrome: !!window.chrome,"
            " langs: navigator.languages, dpr: window.devicePixelRatio,"
            " screen: [screen.width, screen.height],"
            " outer: [outerWidth, outerHeight], inner: [innerWidth, innerHeight],"
            " cdc: Object.getOwnPropertyNames(window).filter(function(n){return n.indexOf('cdc_')===0;}).slice(0,8)};")
        logger.info(f"浏览器指纹: {fp}")
    except Exception as e:
        logger.debug(f"读取浏览器指纹失败（忽略）: {e}")
    # 采集浏览器 console 错误，便于定位前端交互问题
    try:
        from selenium.webdriver.common.log import LogEntry  # noqa: F401
    except Exception:
        pass
    return driver


# 反检测兜底脚本：即使 stealth.min.js 缺失也能隐藏最关键的 webdriver 指纹
_STEALTH_FALLBACK = r"""
(function () {
    try { Object.defineProperty(navigator, 'webdriver', { get: () => false }); } catch (e) {}
    try { if (!window.chrome) { window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){}, app: {} }; } } catch (e) {}
    try {
        Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
    } catch (e) {}
})();
"""

# 诊断用：hook fetch/XHR，记录所有 API 请求的状态码与响应体。
# 仅当环境变量 RAINYUN_API_HOOK=1 时注入，正常运行为零开销。
_API_HOOK_JS = r"""
(function(){
  if (window.__apiHooked) return;
  window.__apiHooked = true;
  window.__apiLog = [];
  const push = function(method, url, status, body) {
    try {
      window.__apiLog.push({t: Date.now() % 100000, m: method,
                            u: String(url).slice(0, 150), s: status,
                            b: String(body).slice(0, 600)});
    } catch(e){}
  };
  const origFetch = window.fetch;
  window.fetch = async function(...args) {
    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
    const method = (args[1] && args[1].method) || 'GET';
    let res;
    try { res = await origFetch.apply(this, args); } catch(e) { throw e; }
    try {
      const clone = res.clone();
      clone.text().then(function(b){ push(method, url, res.status, b); }).catch(function(){});
    } catch(e){}
    return res;
  };
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {
    this.__url = url; this.__method = method;
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function() {
    this.addEventListener('load', function() {
      push(this.__method, this.__url, this.status, this.responseText);
    });
    return origSend.apply(this, arguments);
  };
  // sendBeacon 也记录
  if (navigator.sendBeacon) {
    const origBeacon = navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon = function(url, data) {
      try { push('BEACON', url, 0, (data && data.toString) ? data.toString().slice(0,200) : ''); } catch(e){}
      return origBeacon(url, data);
    };
  }
  // 记录 cap 相关全局错误
  window.addEventListener('error', function(ev){
    try { push('JS-ERROR', String(ev.message).slice(0,150), -1, String(ev.error && ev.error.stack || '').slice(0,300)); } catch(e){}
  });
  window.addEventListener('unhandledrejection', function(ev){
    try { push('PROMISE-REJ', String(ev.reason && ev.reason.message || ev.reason).slice(0,150), -1, ''); } catch(e){}
  });
})();
"""


# 诊断用：捕获 Cap.js instrumentation 的回传数据（cap:instr）。
# 2026-12-11 起 cap 服务端用 detectAutomation 判定 automated_browser，但错误里不带
# blockedBy；这里把 result.d（规范化 JSON 的探针数据）留下来，离线复算即可知道是哪一项 gating 失败。
_CAP_INSTR_HOOK_JS = r"""
(function(){
  if (window.__capInstrHooked) return;
  window.__capInstrHooked = true;
  window.__capInstrMsgs = [];
  window.__capRedeemLog = [];
  // 记录 cap 服务端 /redeem 的原始响应：失败时能看到 blockedBy/flags/reason，
  // 而不是只有 widget 包装后的 automated_browser / interaction 文案。
  try {
    var __of = window.fetch;
    window.fetch = function(){
      var args = arguments;
      return __of.apply(this, args).then(function(res){
        try {
          var u = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
          if (u.indexOf('cap.rainyun.cn') >= 0 && u.indexOf('/redeem') >= 0) {
            res.clone().text().then(function(t){
              try { window.__capRedeemLog.push({u: u, status: res.status, body: t.slice(0, 4000)}); } catch(e){}
            }).catch(function(){});
          }
        } catch(e){}
        return res;
      });
    };
  } catch(e){}
  window.addEventListener('message', function(ev){
    try {
      var d = ev.data;
      if (!d || typeof d !== 'object') return;
      // cap:ready 在 blockChecks（window.onload）之前发出；这里再兜底清一次 cdc_，
      // 以防 ChromeDriver 的注入发生在新文档脚本之后。
      if (d.type === 'cap:ready' && ev.source) {
        try {
          var ps = Object.getOwnPropertyNames(ev.source);
          for (var k = 0; k < ps.length; k++) {
            if (ps[k].indexOf('cdc_') === 0) { try { delete ev.source[ps[k]]; } catch(e){} }
          }
        } catch(e){}
      }
      if (d.type !== 'cap:instr') return;
      var rec = {blocked: !!d.blocked, blockReason: d.blockReason || null, early: !!d.early};
      if (d.blocked && ev.source) {
        // blockChecks 在 iframe 内部就拦截时没有 result；这里按语义复刻几条关键检查
        // （服务端用随机 hash 混淆了字符串，但判断逻辑是固定的），定位具体触发项。
        var diag = {}, w = ev.source;
        try {
          diag.suffixProps = Object.getOwnPropertyNames(w).filter(function(n){
            var u = n.lastIndexOf('_');
            if (u > 3 && u < n.length - 1) {
              var s = n.slice(u + 1);
              return s === 'Array' || s === 'Promise' || s === 'Symbol';
            }
            return false;
          }).slice(0, 8);
        } catch(e){}
        try { diag.cdc = Object.getOwnPropertyNames(w).filter(function(n){return n.indexOf('cdc_') === 0;}).slice(0, 8); } catch(e){}
        try { diag.ua = String(w.navigator.userAgent).slice(0, 120); } catch(e){}
        try { diag.productSub = w.navigator.productSub; } catch(e){}
        try {
          diag.mimeOk = w.navigator.mimeTypes
            ? Object.getPrototypeOf(w.navigator.mimeTypes) === w.MimeTypeArray.prototype
            : null;
        } catch(e){}
        try { diag.evalNative = /\[native code\]/.test(w.Function.prototype.toString.call(w.eval)); } catch(e){}
        try { diag.hasFocus = w.document.hasFocus(); diag.outer = [w.outerWidth, w.outerHeight]; } catch(e){}
        rec.diag = diag;
      }
      var r = d.result;
      if (r && typeof r === 'object') {
        rec.i = r.i; rec.state = r.state;
        var s = r.d;
        rec.d_len = typeof s === 'string' ? s.length : 0;
        rec.d = typeof s === 'string' ? s.slice(0, 200000) : null;
      }
      try {
        var props = Object.getOwnPropertyNames(ev.source || {});
        rec.frame_cdc = props.filter(function(n){ return n.indexOf('cdc_') === 0; }).slice(0, 8);
      } catch(e){}
      window.__capInstrMsgs.push(rec);
    } catch(e){}
  }, true);
})();
"""

# Cap.js 的 blockChecks 会扫描 window 属性名，凡是 `*_Array/_Promise/_Symbol` 结尾就判
# 自动化——而 ChromeDriver 在每个 document（含 iframe）注入 `cdc_..._Array` 等全局。
# 这段脚本只对 Cap 的 instrumentation iframe（srcdoc 里含 cap:instr/cap:ready）清掉这些
# 全局，避免影响顶层页面里 ChromeDriver 自身的序列化 atom。
_CDC_STRIP_CAP_FRAME_JS = r"""
(function(){
  try {
    var fe = window.frameElement;
    if (!fe) return;
    var sd = '';
    try { sd = fe.getAttribute('srcdoc') || ''; } catch(e){}
    if (sd.indexOf('cap:instr') < 0 && sd.indexOf('cap:ready') < 0) return;
    var names = Object.getOwnPropertyNames(window);
    for (var i = 0; i < names.length; i++) {
      if (names[i].indexOf('cdc_') === 0) { try { delete window[names[i]]; } catch(e){} }
    }
  } catch(e){}
})();
"""


def dump_api_log(driver: WebDriver) -> None:
    """RAINYUN_API_HOOK=1 时，把页面记录的所有 API 调用打到日志并落盘。"""
    try:
        entries = driver.execute_script("return window.__apiLog || []")
    except Exception as e:
        logger.warning(f"读取 API 日志失败: {e}")
        return
    if not entries:
        logger.warning("[api-hook] 未捕获任何 API 调用")
        return
    logger.info(f"[api-hook] 共捕获 {len(entries)} 条 API 调用：")
    for e in entries:
        flag = " <<<" if (e.get("s") or 0) >= 400 else ""
        logger.info(f"[api-hook] {e.get('m')} {e.get('u')} -> {e.get('s')}{flag}")
        if (e.get("s") or 0) >= 400:
            logger.info(f"[api-hook]     BODY: {e.get('b')}")
    try:
        os.makedirs("captcha_debug", exist_ok=True)
        with open(os.path.join("captcha_debug", "api_log.json"), "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        logger.info("[api-hook] 已写入 captcha_debug/api_log.json")
    except Exception as e:
        logger.debug(f"写入 API 日志失败: {e}")
    # 所有级别的浏览器 console（不过滤 SEVERE），看前端是否报错
    try:
        logs = driver.get_log("browser")
        logger.info(f"[api-hook] 浏览器 console {len(logs)} 条：")
        for entry in logs:
            logger.info(f"[console:{entry.get('level')}] {(entry.get('message') or '')[:250]}")
    except Exception as e:
        logger.debug(f"读取 console 失败: {e}")
    # 性能日志（覆盖 Web Worker 的网络请求，JS hook 抓不到 worker 里的 fetch）
    try:
        perf = driver.get_log("performance")
        reqs = []
        for entry in perf:
            try:
                msg = json.loads(entry["message"])["message"]
                m = msg.get("method")
                if m == "Network.requestWillBeSent":
                    url = msg["params"]["request"]["url"]
                    if any(k in url for k in ("cap.", "captcha", "challenge", "rainyun.cn")):
                        reqs.append(("REQ", msg["params"]["request"].get("method"), url[:130]))
                elif m == "Network.responseReceived":
                    url = msg["params"]["response"]["url"]
                    if any(k in url for k in ("cap.", "captcha", "challenge", "rainyun.cn")):
                        reqs.append(("RESP", str(msg["params"]["response"].get("status")), url[:130]))
                elif m == "Network.loadingFailed":
                    reqs.append(("FAIL", str(msg["params"].get("errorText")), str(msg["params"].get("type"))))
            except Exception:
                continue
        logger.info(f"[perf] 网络事件 {len(reqs)} 条（cap/challenge/rainyun）：")
        for kind, a, b in reqs[-60:]:
            logger.info(f"[perf] {kind} {a} {b}")
    except Exception as e:
        logger.debug(f"读取 performance 日志失败: {e}")



def _load_stealth_js() -> str:
    """读取仓库根目录的 stealth.min.js（puppeteer-extra-stealth），并追加兜底脚本。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stealth.min.js")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read() + "\n" + _STEALTH_FALLBACK
    except Exception as e:
        logger.warning(f"读取 stealth.min.js 失败，改用内置反检测脚本: {e}")
        return _STEALTH_FALLBACK


def _apply_stealth(driver: WebDriver) -> None:
    """通过 CDP 在每次新文档加载前注入反检测脚本。"""
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": _load_stealth_js()},
        )
        logger.info("已注入反自动化检测脚本（navigator.webdriver 等指纹）")
    except Exception as e:
        logger.warning(f"注入反检测脚本失败（可能非 Chromium 内核）: {e}")


def log_browser_console_errors(driver: WebDriver, limit: int = 5) -> None:
    """输出浏览器 console 中最近的错误日志（用于诊断前端交互问题）。"""
    try:
        logs = driver.get_log("browser")
        errors = [e for e in logs if e.get("level") == "SEVERE"]
        for entry in errors[-limit:]:
            msg = (entry.get("message") or "")[:300]
            logger.info(f"[console-error] {msg}")
        if not errors:
            logger.info("[console-error] 无 SEVERE 级别日志")
    except Exception as e:
        logger.info(f"[console-error] 读取失败: {type(e).__name__}")


def download_image(url: str, output_path: str) -> bool:
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    last_error = None
    for attempt in range(1, DOWNLOAD_MAX_RETRIES + 1):
        try:
            response = requests.get(url, timeout=DOWNLOAD_TIMEOUT)
            if response.status_code == 200:
                with open(output_path, "wb") as f:
                    f.write(response.content)
                return True
            last_error = f"status_code={response.status_code}"
            logger.warning(f"下载图片失败 (第 {attempt} 次): {last_error}, URL: {url}")
        except requests.RequestException as e:
            last_error = str(e)
            logger.warning(f"下载图片失败 (第 {attempt} 次): {e}, URL: {url}")
        if attempt < DOWNLOAD_MAX_RETRIES:
            time.sleep(DOWNLOAD_RETRY_DELAY)
    logger.error(f"下载图片失败，已重试 {DOWNLOAD_MAX_RETRIES} 次: {last_error}, URL: {url}")
    return False


def get_url_from_style(style):
    # 修复：添加空值保护
    if not style:
        raise ValueError("style 属性为空，无法解析 URL")
    match = re.search(r"url\(([^)]+)\)", style, re.IGNORECASE)
    if not match:
        raise ValueError(f"无法从 style 中解析 URL: {style}")
    url = match.group(1).strip().strip('"').strip("'")
    return url


def get_width_from_style(style):
    # 修复：添加空值保护
    if not style:
        raise ValueError("style 属性为空，无法解析宽度")
    match = re.search(r"width\s*:\s*([\d.]+)px", style, re.IGNORECASE)
    if not match:
        raise ValueError(f"无法从 style 中解析宽度: {style}")
    return float(match.group(1))


def get_height_from_style(style):
    # 修复：添加空值保护
    if not style:
        raise ValueError("style 属性为空，无法解析高度")
    match = re.search(r"height\s*:\s*([\d.]+)px", style, re.IGNORECASE)
    if not match:
        raise ValueError(f"无法从 style 中解析高度: {style}")
    return float(match.group(1))


def get_element_size(element) -> tuple[float, float]:
    size = element.size or {}
    width = size.get("width", 0)
    height = size.get("height", 0)
    if not width or not height:
        raise ValueError("无法从元素尺寸解析宽高")
    return float(width), float(height)


def _human_track(dx: float, dy: float, steps: int | None = None) -> list[tuple[int, int]]:
    """ease-out 拆分位移，返回逐段 [(step_x, step_y), ...]，末段补齐取整误差"""
    steps = steps or max(4, min(14, int(max(abs(dx), abs(dy)) ** 0.5)))
    weights = [(steps - i) ** 1.5 for i in range(steps)]
    total = sum(weights)

    track, moved_x, moved_y, acc = [], 0, 0, 0.0
    for w in weights:
        acc += w
        to_x, to_y = round(dx * acc / total), round(dy * acc / total)
        track.append((to_x - moved_x, to_y - moved_y))
        moved_x, moved_y = to_x, to_y
    track[-1] = (track[-1][0] + dx - moved_x, track[-1][1] + dy - moved_y)
    return track


def click_captcha_point(ctx: RuntimeContext, slide_bg, offset_x: float, offset_y: float) -> bool:
    """点击验证码图片内的 (offset_x, offset_y)；offset 相对元素左上角，分多段移动避免瞬移被判为脚本"""
    try:
        width, height = ctx.driver.execute_script(
            "const r = arguments[0].getBoundingClientRect();"
            "return [r.width, r.height];", slide_bg)
        if width <= 0 or height <= 0:
            logger.warning(f"验证码图片尺寸异常: {width}x{height}，跳过点击")
            return False

        # move_to_element 把光标放在元素中心，所以偏移量相对中心算
        dx = int(offset_x - width / 2)
        dy = int(offset_y - height / 2)

        actions = ActionChains(ctx.driver)
        actions.move_to_element(slide_bg)
        for step_x, step_y in _human_track(dx, dy):
            if step_x or step_y:
                actions.move_by_offset(step_x, step_y)
            actions.pause(random.uniform(0.01, 0.03))
        actions.click().perform()
        return True
    except Exception as e:
        logger.warning(f"点击验证码坐标失败: {e}")
        return False


def _has_duplicate_points(positions, min_distance: float = 30.0) -> bool:
    """识别结果里出现过于接近的两个点，基本可以判定识别错误"""
    for i in range(len(positions)):
        for j in range(i + 1, len(positions)):
            if (abs(positions[i][0] - positions[j][0]) < min_distance
                    and abs(positions[i][1] - positions[j][1]) < min_distance):
                return True
    return False


def get_slide_bg_layout(driver: WebDriver, slide_bg) -> dict:
    """读取 slideBg 的实际渲染布局（含 CSS 变换后的尺寸）"""
    return driver.execute_script(
        "const el = arguments[0];"
        "const r = el.getBoundingClientRect();"
        "const cs = getComputedStyle(el);"
        "return {left: r.left, top: r.top, width: r.width, height: r.height,"
        "transform: cs.transform, zoom: cs.zoom,"
        "style: (el.getAttribute('style') || '').slice(0, 300)};",
        slide_bg,
    ) or {}


def probe_captcha_hit(driver: WebDriver, target_x: float, target_y: float) -> dict | None:
    """用 elementFromPoint 校验目标点是否真的落在 slideBg 上（坐标映射错误会立刻暴露）"""
    try:
        return driver.execute_script(
            "const b = document.getElementById('slideBg').getBoundingClientRect();"
            "const el = document.elementFromPoint(b.left + arguments[0], b.top + arguments[1]);"
            "if (!el) return null;"
            "return {tag: el.tagName, id: el.id, cls: String(el.className).slice(0, 120)};",
            target_x,
            target_y,
        )
    except Exception as e:
        logger.debug(f"elementFromPoint 探测失败: {e}")
        return None


def save_captcha_debug(ctx: RuntimeContext, attempt: int, positions=None) -> None:
    """把验证码原图/标注图/截图保存到 captcha_debug/，GitHub Actions 会作为 artifact 上传"""
    try:
        debug_dir = os.path.join(os.getcwd(), "captcha_debug")
        os.makedirs(debug_dir, exist_ok=True)
        for name in ("captcha.jpg", "sprite.jpg"):
            src = temp_path(ctx, name)
            dst = os.path.join(debug_dir, f"a{attempt:02d}_{name}")
            if os.path.exists(src) and not os.path.exists(dst):
                shutil.copy(src, dst)
        if positions:
            bg = cv2.imread(temp_path(ctx, "captcha.jpg"))
            if bg is not None:
                for i, (x, y) in enumerate(positions):
                    cv2.circle(bg, (int(x), int(y)), 24, (0, 0, 255), 3)
                    cv2.putText(bg, str(i + 1), (int(x) - 8, int(y) + 10),
                                cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 0), 2)
                cv2.imwrite(os.path.join(debug_dir, f"a{attempt:02d}_annotated.jpg"), bg)
        shot = os.path.join(debug_dir, f"a{attempt:02d}_frame.png")
        if not os.path.exists(shot):
            try:
                with open(shot, "wb") as f:
                    f.write(ctx.driver.get_screenshot_as_png())
            except Exception as e:
                logger.debug(f"保存验证码截图失败: {e}")
    except Exception as e:
        logger.debug(f"保存验证码调试图失败: {e}")


def process_captcha(ctx: RuntimeContext, retry_count: int = 0):
    if retry_count >= CAPTCHA_RETRY_LIMIT:
        logger.error("验证码重试次数过多，任务失败")
        return False
    try:
        download_captcha_img(ctx)
        save_captcha_debug(ctx, retry_count + 1)
        logger.info(f"开始识别验证码 (第 {retry_count + 1} 次尝试)")

        # ICR 模板匹配：黑色区域提取 + ±45° 旋转匹配，替代旧的 SIFT 方案
        positions = ICR.find_part_positions(
            temp_path(ctx, "captcha.jpg"),
            temp_path(ctx, "sprite.jpg"),
            'template',
        )

        captcha = cv2.imread(temp_path(ctx, "captcha.jpg"))
        if captcha is None:
            logger.error("验证码背景图读取失败，可能下载不完整")
            raise CaptchaRetryableError("验证码图片读取失败")
        raw_w, raw_h = captcha.shape[1], captcha.shape[0]
        logger.info(f"验证码背景图尺寸: {raw_w}x{raw_h}")

        if positions and len(positions) >= 2 and _has_duplicate_points(positions):
            logger.warning(f"识别结果存在重复/过近的图案位置: {positions}，判定识别失败")
            positions = None

        if not positions:
            logger.error("验证码识别失败，正在重试")
        else:
            logger.info(f"识别到 {len(positions)} 个图案位置")
            save_captcha_debug(ctx, retry_count + 1, positions)
            all_clicked = True
            slide_bg = ctx.wait.until(EC.presence_of_element_located((By.XPATH, '//*[@id="slideBg"]')))
            # 关键修复：tencent 验证码内容按自然尺寸绘制（如 640x640），再由 CSS 缩放到 iframe 内显示。
            # 点击坐标必须映射到「渲染后的实际尺寸」，而不是 style 里的原始宽度/高度。
            layout = get_slide_bg_layout(ctx.driver, slide_bg)
            logger.info(f"slideBg 布局: {layout}")
            bg_width = float(layout.get("width") or 0)
            bg_height = float(layout.get("height") or 0)
            if bg_width <= 0 or bg_height <= 0:
                raise CaptchaRetryableError("slideBg 渲染尺寸异常")
            logger.info(f"坐标映射: 图像 {raw_w}x{raw_h} -> 渲染 {bg_width:.1f}x{bg_height:.1f}")

            for i, (x, y) in enumerate(positions):
                target_x = x / raw_w * bg_width
                target_y = y / raw_h * bg_height
                hit = probe_captcha_hit(ctx.driver, target_x, target_y)
                logger.info(
                    f"图案 {i + 1} 图像坐标 ({int(x)}, {int(y)}) -> 点击坐标 "
                    f"({target_x:.1f}, {target_y:.1f}) 命中元素: {hit}"
                )
                if not click_captcha_point(ctx, slide_bg, target_x, target_y):
                    logger.error("验证码坐标点击失败，跳过提交并刷新重试")
                    all_clicked = False
                    break
                if i < len(positions) - 1:
                    # 拟人间隔，避免连续点击被判定为脚本
                    time.sleep(random.uniform(0.4, 0.9))

            if all_clicked:
                try:
                    host_html = ctx.driver.execute_script(
                        "const el = document.getElementById('slideBg');"
                        "const host = el && el.parentElement;"
                        "return host ? host.outerHTML.slice(0, 1800) : '';")
                    logger.info(f"点击后标记层 HTML: {host_html}")
                except Exception as e:
                    logger.debug(f"读取标记层失败: {e}")
                confirm = ctx.wait.until(
                    EC.presence_of_element_located((By.XPATH, '//*[@id="tcStatus"]/div[2]/div[2]/div/div')))
                logger.info("提交验证码")
                confirm.click()
                time.sleep(5)
                result_el = ctx.wait.until(EC.presence_of_element_located((By.XPATH, '//*[@id="tcOperation"]')))
                if 'show-success' in result_el.get_attribute("class"):
                    logger.info("验证码通过")
                    return True
                else:
                    logger.error("验证码未通过，正在重试")

        reload_btn = ctx.driver.find_element(By.XPATH, '//*[@id="reload"]')
        time.sleep(2)
        reload_btn.click()
        time.sleep(2)
        return process_captcha(ctx, retry_count + 1)
    except (TimeoutException, ValueError, CaptchaRetryableError) as e:
        # 修复：仅捕获预期异常（超时、解析失败、下载失败），其他程序错误直接抛出便于排查
        logger.error(f"验证码处理异常: {type(e).__name__} - {e}")
        # 尝试刷新验证码重试（多选择器兜底）
        try:
            reload_btn = None
            for selector in [
                (By.XPATH, '//*[@id="reload"]'),
                (By.CSS_SELECTOR, '#reload'),
                (By.CSS_SELECTOR, '.tc-fg-item-refresh'),
                (By.CSS_SELECTOR, '[id*="reload"]'),
            ]:
                try:
                    reload_btn = ctx.driver.find_element(*selector)
                    if reload_btn and reload_btn.is_displayed():
                        break
                    reload_btn = None
                except Exception:
                    continue
            if reload_btn:
                logger.info("找到刷新按钮，点击刷新验证码")
                time.sleep(2)
                reload_btn.click()
                time.sleep(3)
                return process_captcha(ctx, retry_count + 1)
            else:
                logger.error("未找到任何刷新按钮，放弃重试")
                return False
        except Exception as refresh_error:
            logger.error(f"无法刷新验证码，放弃重试: {refresh_error}")
            return False


def download_captcha_img(ctx: RuntimeContext):
    clear_temp_dir(ctx.temp_dir)
    # headless 下弹层可能位于视口外导致 visibility 误报，统一改为 presence。
    # 同时验证码内容（style/src）可能晚于元素出现，需等待其就绪。
    def _slide_bg_ready(d):
        el = d.find_elements(By.XPATH, '//*[@id="slideBg"]')
        if not el:
            logger.debug("slideBg 尚未出现")
            return False
        try:
            style = el[0].get_attribute("style") or ""
            if not style.strip():
                logger.info(f"slideBg 已出现但 style 为空: outerHTML={ (el[0].get_attribute('outerHTML') or '')[:200] }")
            return bool(get_url_from_style(style))
        except Exception:
            return False

    ctx.wait.until(_slide_bg_ready)
    slide_bg = ctx.driver.find_element(By.XPATH, '//*[@id="slideBg"]')
    img1_style = slide_bg.get_attribute("style")
    img1_url = get_url_from_style(img1_style)
    logger.info("开始下载验证码图片(1): " + img1_url)
    # 修复：检查下载是否成功
    if not download_image(img1_url, temp_path(ctx, "captcha.jpg")):
        raise CaptchaRetryableError("验证码背景图下载失败")

    def _sprite_ready(d):
        els = d.find_elements(By.XPATH, '//*[@id="instruction"]/div/img')
        if not els:
            return False
        try:
            return bool((els[0].get_attribute("src") or "").strip())
        except Exception:
            return False

    ctx.wait.until(_sprite_ready)
    sprite = ctx.driver.find_element(By.XPATH, '//*[@id="instruction"]/div/img')
    img2_url = sprite.get_attribute("src")
    logger.info("开始下载验证码图片(2): " + img2_url)
    # 修复：检查下载是否成功
    if not download_image(img2_url, temp_path(ctx, "sprite.jpg")):
        raise CaptchaRetryableError("验证码小图下载失败")


def check_captcha(ctx: RuntimeContext) -> bool:
    raw = cv2.imread(temp_path(ctx, "sprite.jpg"))
    # 修复：检查图片是否成功读取
    if raw is None:
        logger.error("验证码小图读取失败，可能下载不完整")
        return False
    for i in range(3):
        w = raw.shape[1]
        temp = raw[:, w // 3 * i: w // 3 * (i + 1)]
        cv2.imwrite(temp_path(ctx, f"sprite_{i + 1}.jpg"), temp)
        with open(temp_path(ctx, f"sprite_{i + 1}.jpg"), mode="rb") as f:
            temp_rb = f.read()
        if ctx.ocr.classification(temp_rb) in ["0", "1"]:
            return False
    return True


# 检查是否存在重复坐标,快速判断识别错误
def check_answer(d: dict) -> bool:
    # 修复：空字典或不完整结果直接返回 False
    # 需要 3 个 sprite 的 similarity + position = 6 个键
    if not d or len(d) < 6:
        logger.warning(f"验证码识别结果不完整，当前仅有 {len(d)} 个键，预期至少 6 个")
        return False
    flipped = dict()
    for key in d.keys():
        flipped[d[key]] = key
    return len(d.values()) == len(flipped.keys())


def compute_similarity(img1_path, img2_path):
    img1 = cv2.imread(img1_path, cv2.IMREAD_GRAYSCALE)
    img2 = cv2.imread(img2_path, cv2.IMREAD_GRAYSCALE)

    sift = cv2.SIFT_create()
    kp1, des1 = sift.detectAndCompute(img1, None)
    kp2, des2 = sift.detectAndCompute(img2, None)

    if des1 is None or des2 is None:
        return 0.0, 0

    bf = cv2.BFMatcher()
    matches = bf.knnMatch(des1, des2, k=2)

    good = [m for m_n in matches if len(m_n) == 2 for m, n in [m_n] if m.distance < 0.8 * n.distance]

    if len(good) == 0:
        return 0.0, 0

    similarity = len(good) / len(matches)
    return similarity, len(good)


def open_reward_page(ctx: RuntimeContext, timeout: int) -> bool:
    """打开赚取积分页：按“站内菜单点击 -> 直接 URL -> JS 跳转”顺序尝试"""
    reward_path = "/account/reward/earn"
    target_url = build_app_url(reward_path)

    def _wait_url(wait_sec: int = 8) -> bool:
        try:
            return bool(WebDriverWait(ctx.driver, wait_sec, poll_frequency=0.5).until(EC.url_contains(reward_path)))
        except TimeoutException:
            return False

    # 1. 优先尝试点击站内菜单跳转（避免 SPA 完整重载）
    try:
        links = ctx.driver.find_elements(By.XPATH, "//a[contains(@href, '/account/reward/earn')]")
        for link in links:
            try:
                if link.is_displayed() and link.is_enabled():
                    link.click()
                    if _wait_url(8):
                        logger.info("通过站内菜单进入赚取积分页")
                        dismiss_modal_confirm(ctx.driver, 2.0)
                        return True
            except Exception:
                try:
                    ctx.driver.execute_script("arguments[0].click();", link)
                    if _wait_url(8):
                        logger.info("通过站内菜单(JS)进入赚取积分页")
                        dismiss_modal_confirm(ctx.driver, 2.0)
                        return True
                except Exception:
                    continue
    except Exception:
        pass

    # 2. 直接 URL 访问
    ctx.driver.get(target_url)
    if _wait_url(max(8, timeout)):
        logger.info("通过直接 URL 进入赚取积分页")
        dismiss_modal_confirm(ctx.driver, 2.0)
        return True

    # 3. JS 兜底跳转
    fallback_url = f"{target_url}?_ts={int(time.time() * 1000)}"
    try:
        ctx.driver.execute_script("window.location.assign(arguments[0]);", fallback_url)
    except Exception:
        ctx.driver.get(fallback_url)
    ok = _wait_url(max(10, timeout))
    dismiss_modal_confirm(ctx.driver, 2.0)
    return ok


def get_daily_sign_header_text(driver: WebDriver) -> str:
    """只读取“每日签到”卡片头部/容器内的可见文本，绝不读取全页 page_source"""
    for xpath in (XPATH_CONFIG["SIGN_IN_HEADER"], XPATH_CONFIG["SIGN_IN_HEADER_FALLBACK"]):
        try:
            elements = driver.find_elements(By.XPATH, xpath)
            if elements:
                raw_text = (elements[0].get_attribute("innerText") or elements[0].text or "").strip()
                text = re.sub(r"\s+", " ", raw_text).strip()
                if text:
                    return text
        except Exception:
            continue
    return ""


def get_daily_sign_card_text(driver: WebDriver) -> str:
    """读取“每日签到”整个卡片的可见文本（用于诊断）"""
    try:
        elements = driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_CARD"])
        if elements:
            raw_text = (elements[0].get_attribute("innerText") or elements[0].text or "").strip()
            return re.sub(r"\s+", " ", raw_text).strip()
    except Exception:
        pass
    return ""


def detect_daily_sign_done_pattern(driver: WebDriver) -> str | None:
    """仅在“每日签到”模块头部文本中检测完成态关键字"""
    header_text = get_daily_sign_header_text(driver)
    for pattern in DAILY_SIGN_DONE_PATTERNS:
        if pattern in header_text:
            return pattern
    return None


def wait_daily_sign_done_pattern(driver: WebDriver, timeout: int = 12) -> str | None:
    """等待“每日签到”模块状态变为已完成/已领取"""
    wait = WebDriverWait(driver, timeout, poll_frequency=0.5)
    try:
        return wait.until(lambda d: detect_daily_sign_done_pattern(d) or False)
    except TimeoutException:
        return None


def detect_daily_sign_bind_required(driver: WebDriver) -> str | None:
    """检测新版前端的「签到前需完成绑定」门槛（2026-12-10 站点改版）。

    前端源码 DailyCheckIn 组件的计算属性：
        bindTip = !Phone && !WechatOpenID ? "签到前请先绑定手机号和微信"
                : !Phone                  ? "签到前请先绑定手机号"
                : !WechatOpenID           ? "签到前请先绑定微信" : ""
    有 bindTip 时卡片徽标显示「需绑定」、弹窗标题变「签到前需完成绑定」，且服务端返回的
    任务 Status≠1 → 奖励按钮 disabled：点不动、不会发起 cap challenge、Cap 组件库也不会加载。
    这是账户资质门槛（短信/微信绑定），脚本无法代办，必须在站点账号设置里人工绑定。

    返回具体提示文案；未检测到绑定要求时返回 None。
    """
    header_text = get_daily_sign_header_text(driver)
    matched = any(p in header_text for p in DAILY_SIGN_BIND_REQUIRED_PATTERNS)
    # 弹窗已打开时，具体提示只在面板文本里；弹窗未打开时先看卡片徽标「需绑定」。
    panels = driver.find_elements(By.XPATH, XPATH_CONFIG["DAILY_SIGN_MODAL"]) if matched else []
    for panel in panels:
        try:
            panel_text = re.sub(r"\s+", " ", (panel.get_attribute("innerText") or ""))
            m = re.search(r"签到前请先绑定(?:手机号和微信|手机号|微信)", panel_text)
            if m:
                return m.group(0)
        except Exception:
            continue
    if matched:
        # 没拿到具体文案时回退到通用描述
        if "手机号和微信" in header_text:
            return "签到前请先绑定手机号和微信"
        return "需绑定手机号/微信"
    return None


def wait_daily_sign_section_ready(ctx: RuntimeContext, timeout: int) -> bool:
    """等待“每日签到”卡片渲染就绪"""
    wait_sec = max(25, timeout)
    wait = WebDriverWait(ctx.driver, wait_sec, poll_frequency=0.5)

    def _probe(d: WebDriver) -> bool:
        if d.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"]):
            return True
        if d.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_CARD"]):
            return True
        return bool(d.find_elements(By.XPATH, "//span[contains(normalize-space(.), '每日签到')]"))

    try:
        return bool(wait.until(_probe))
    except TimeoutException:
        return False


def find_daily_sign_claim_button(ctx: RuntimeContext, timeout: int):
    """在“每日签到”模块内寻找可点击的领取按钮"""
    wait = WebDriverWait(ctx.driver, timeout, poll_frequency=0.5)

    def _locate(d: WebDriver):
        best_hidden = None
        for xpath in (XPATH_CONFIG["SIGN_IN_BTN"], XPATH_CONFIG["SIGN_IN_BTN_LEGACY"], XPATH_CONFIG["SIGN_IN_BTN_FALLBACK"]):
            elems = d.find_elements(By.XPATH, xpath)
            for el in elems:
                try:
                    if not el.is_enabled():
                        continue
                    if el.is_displayed():
                        return el
                    # 新版卡片头按钮在部分布局下判定为不可见（如被 overlay 遮挡），
                    # 但 JS 点击仍能触发其 click 监听打开弹窗，先记住它作为兜底。
                    if best_hidden is None:
                        best_hidden = el
                except Exception:
                    continue
        return best_hidden or False

    return wait.until(_locate)


def get_daily_sign_button_diagnostic(driver: WebDriver) -> str:
    """返回有限的签到按钮候选诊断，供定位失败日志使用。"""
    details = []
    for key in ("SIGN_IN_BTN", "SIGN_IN_BTN_LEGACY", "SIGN_IN_BTN_FALLBACK"):
        try:
            elements = driver.find_elements(By.XPATH, XPATH_CONFIG[key])
            for element in elements[:2]:
                try:
                    text = re.sub(r"\s+", " ", (element.get_attribute("innerText") or element.text or "")).strip()
                    styles = driver.execute_script(
                        """let n=arguments[0], out=[]; for(let i=0;n&&i<5;i++,n=n.parentElement){
                        let s=getComputedStyle(n),r=n.getBoundingClientRect();
                        out.push(n.tagName.toLowerCase()+'.'+String(n.className||'').replace(/\\s+/g,'.')+
                        '{display:'+s.display+',visibility:'+s.visibility+',opacity:'+s.opacity+
                        ',rect:'+Math.round(r.width)+'x'+Math.round(r.height)+'@'+Math.round(r.x)+','+Math.round(r.y)+'}');}
                        return out.join(' <- ');""",
                        element,
                    )
                    details.append(
                        f"{key}:tag={element.tag_name}, visible={element.is_displayed()}, enabled={element.is_enabled()}, text=[{text[:100]}], styles=[{styles}]"
                    )
                except Exception as e:
                    details.append(f"{key}: candidate inspection failed ({type(e).__name__})")
            if not elements:
                details.append(f"{key}: no matches")
        except Exception as e:
            details.append(f"{key}: XPath error ({type(e).__name__})")
    try:
        generic = driver.find_elements(By.XPATH, "//*[contains(normalize-space(.), '去签到')]")
        other_matches = []
        for element in generic:
            try:
                text = re.sub(r"\s+", " ", (element.get_attribute("innerText") or element.text or "")).strip()
                if not text or len(text) > 100:
                    continue
                styles = driver.execute_script(
                    """let n=arguments[0], out=[]; for(let i=0;n&&i<4;i++,n=n.parentElement){
                    let s=getComputedStyle(n),r=n.getBoundingClientRect();
                    out.push(n.tagName.toLowerCase()+'.'+String(n.className||'').replace(/\\s+/g,'.')+
                    '{display:'+s.display+',visibility:'+s.visibility+',rect:'+Math.round(r.width)+'x'+Math.round(r.height)+'}');}
                    return out.join(' <- ');""",
                    element,
                )
                other_matches.append(f"{element.tag_name},visible={element.is_displayed()},text=[{text}],styles=[{styles}]")
                if len(other_matches) >= 8:
                    break
            except Exception:
                continue
        details.append("page text candidates=[" + " | ".join(other_matches) + "]")
    except Exception as e:
        details.append(f"page text query failed ({type(e).__name__})")
    return " | ".join(details)


def switch_to_visible_captcha_frame(driver: WebDriver, timeout: int = 10):
    """切换到真正弹出验证码的腾讯 iframe。

    headless 布局下弹层可能整体位于视口外，is_displayed() 会误报 False，
    因此不能依赖它。但页面可能残留隐藏的验证码占位 iframe，需按尺寸过滤：
    - 宽高为 0：未渲染的占位
    - 300x150：iframe 默认尺寸，隐藏 iframe 的典型特征（真实验证码约 320x480+）
    """
    driver.switch_to.default_content()

    def _visible_frame(d):
        frames = d.find_elements(By.XPATH, CAPTCHA_IFRAME_XPATH)
        for i, frame in enumerate(frames):
            try:
                logger.info(
                    f"验证码 iframe 候选{i}: id={frame.get_attribute('id')}, size={frame.size}, "
                    f"rect={frame.rect}, displayed={frame.is_displayed()}"
                )
            except Exception:
                pass
        for frame in frames:
            try:
                size = frame.size or {}
                w, h = size.get("width", 0), size.get("height", 0)
                if w <= 0 or h <= 0:
                    continue
                if (w, h) == (300, 150):
                    # iframe 默认尺寸：隐藏的残留占位，真实验证码不会是此尺寸
                    continue
                return frame
            except Exception:
                continue
        return False

    frame = WebDriverWait(driver, timeout, poll_frequency=0.5).until(_visible_frame)
    try:
        os.makedirs("captcha_debug", exist_ok=True)
        with open(os.path.join("captcha_debug", f"iframe_{int(time.time())}.png"), "wb") as f:
            f.write(frame.screenshot_as_png)
    except Exception as e:
        logger.debug(f"保存验证码 iframe 截图失败: {e}")
    driver.switch_to.frame(frame)
    return frame


def switch_to_new_window_if_opened(driver: WebDriver, existing_handles: set[str], timeout: float = 2.0) -> bool:
    """签到按钮可能打开独立页面；发现新窗口时切换过去继续检测交互。"""
    try:
        new_handle = WebDriverWait(driver, timeout, poll_frequency=0.25).until(
            lambda d: next((handle for handle in d.window_handles if handle not in existing_handles), False)
        )
    except TimeoutException:
        return False
    driver.switch_to.window(new_handle)
    logger.info("签到操作打开了新窗口，已切换到新窗口继续处理")
    return True


def log_sign_modal_diagnostic(driver: WebDriver, stage: str) -> None:
    """输出弹窗/奖励按钮状态诊断，帮助定位新版签到弹窗交互问题。"""
    try:
        panels = driver.find_elements(By.XPATH, XPATH_CONFIG["DAILY_SIGN_MODAL"])
        logger.info(f"[{stage}] 每日签到弹窗面板数量: {len(panels)}")
        for i, panel in enumerate(panels[:2]):
            try:
                logger.info(
                    f"[{stage}] 面板{i}: displayed={panel.is_displayed()}, "
                    f"text=[{re.sub(chr(10), ' ', (panel.get_attribute('innerText') or '')[:120])}]"
                )
            except Exception as e:
                logger.warning(f"[{stage}] 面板{i} 读取失败: {type(e).__name__}")
        rewards = driver.find_elements(By.XPATH, DAILY_SIGN_REWARD_BTN_XPATH)
        logger.info(f"[{stage}] 奖励按钮数量: {len(rewards)}")
        for btn in rewards[:3]:
            try:
                styles = driver.execute_script(
                    """let n=arguments[0], out=[];
                    for(let i=0;n&&i<6;i++,n=n.parentElement){
                      let s=getComputedStyle(n),r=n.getBoundingClientRect();
                      out.push(n.tagName.toLowerCase()+'.'+String(n.className||'').trim().replace(/\\s+/g,'.')+
                      '{display:'+s.display+',visibility:'+s.visibility+',opacity:'+s.opacity+
                      ',rect:'+Math.round(r.width)+'x'+Math.round(r.height)+'}');
                    }
                    return out.join(' <- ');""",
                    btn,
                )
                logger.info(f"[{stage}] 奖励按钮: displayed={btn.is_displayed()}, enabled={btn.is_enabled()}, styles=[{styles}]")
            except Exception as e:
                logger.warning(f"[{stage}] 奖励按钮读取失败: {type(e).__name__}")
    except Exception as e:
        logger.warning(f"[{stage}] 弹窗诊断失败: {type(e).__name__}")


def _reward_btn_state(btn, driver) -> dict:
    """读取奖励按钮状态用于诊断。

    弹窗里两个奖励（500 积分 / 抽奖券 ×1）默认都「可任选一种」，常规样式本就可能是
    opacity≈0.65、点击后进入处理态 enabled=False——这些属正常，不能据此判「锁定」。
    只有 class/文本明确表示「已领取/明日」才算不可领。
    """
    cls = (btn.get_attribute("class") or "").lower()
    text = re.sub(r"\s+", " ", (btn.get_attribute("innerText") or btn.text or "")).strip()
    done = ("claimed" in cls) or ("done" in cls) or any(
        k in text for k in ("已领", "已签", "明日", "不可领"))
    return {"class": cls, "text": text, "done": done}


def click_daily_sign_reward_button(driver: WebDriver, timeout: int = 10) -> bool:
    """在新版“每日签到”弹窗中点击奖励按钮（默认 500 积分）。

    前端流程：点击卡片头打开弹窗 -> 弹窗内选择奖励 -> 触发腾讯验证码。
    「每天可任选一种奖励」，两个奖励默认可选；只有 class/文本明确为「已领取/明日」
    时才跳过。不要用 is_displayed()/is_enabled() 当门槛（headless 下弹层在视口外会误报）。
    """
    wait = WebDriverWait(driver, timeout, poll_frequency=0.5)

    def _find(d: WebDriver):
        # headless 下 is_displayed()/is_enabled() 对弹层会误报，不能用它们当门槛；
        # 只要 DOM 里存在奖励按钮即可，「已领取/明日」由 _reward_btn_state 文本判定。
        try:
            for btn in d.find_elements(By.XPATH, DAILY_SIGN_REWARD_BTN_XPATH):
                st = _reward_btn_state(btn, d)
                if not st["done"]:
                    return btn
        except Exception:
            pass
        return False

    try:
        reward_btn = wait.until(_find)
    except TimeoutException:
        # 没有找到奖励按钮（弹窗未打开或渲染失败），诊断后判失败。
        log_sign_modal_diagnostic(driver, "奖励按钮等待超时")
        try:
            for btn in driver.find_elements(By.XPATH, DAILY_SIGN_REWARD_BTN_XPATH):
                st = _reward_btn_state(btn, driver)
                logger.info(
                    f"奖励按钮判定 done={st['done']} class={st['class'][:60]} text=[{st['text'][:40]}]"
                )
        except Exception:
            pass
        return False
    reward_text = re.sub(r"\s+", " ", (reward_btn.get_attribute("innerText") or reward_btn.text or "").strip())
    # 2026-12-10 起：账户未完成手机号/微信绑定时，任务 Status≠1，奖励按钮原生 disabled。
    # 对 disabled 按钮执行 ActionChains/JS click 都是空操作，只会白等验证码并最终误报
    # 「cap-widget not defined」。这里直接判不可领，把真实原因留给调用方日志。
    # 注意：按钮点下后的处理中态也会 enabled=False，所以只在点击前检查。
    try:
        if not reward_btn.is_enabled():
            log_sign_modal_diagnostic(driver, "奖励按钮不可点击")
            logger.error(
                "奖励按钮处于 disabled，任务当前不可领取（常见原因：站点要求先绑定手机号/微信，"
                "或今日已领取）。不再强行点击。"
            )
            return False
    except Exception:
        pass
    # 关键修复：必须用「真实可信用户手势」（isTrusted=true）点击奖励按钮。
    # 旧代码用 execute_script("arguments[0].click()") 是 JS 合成点击（isTrusted=false），
    # 腾讯防水墙（人机验证）会判定为非真实用户，直接判「人机验证失败」，导致签到请求被
    # 服务端 403 拒绝、验证码 iframe 异常。手动浏览器能成功就是因为是真实点击。
    # 用 ActionChains 模拟真实鼠标移动+点击；headless 下奖励按钮可见性可能误报 False，
    # 所以不用 is_displayed() 当门槛，直接 move_to_element + click（move 会自动处理坐标）。
    # 点击前唤醒窗口：Cap behavior 采集读取的是点击那一刻的 visibilityState。
    ensure_page_active(driver, "点击奖励前")
    try:
        ActionChains(driver).move_to_element(reward_btn).pause(0.4).click().perform()
        logger.info(f"已点击每日签到弹窗奖励按钮: [{reward_text}]")
    except Exception as e:
        # 兜底：万一 ActionChains 失败（元素被遮挡等），退回到 JS 点击，但仍记录警告
        logger.warning(f"奖励按钮 ActionChains 点击失败，退回 JS 点击: {type(e).__name__}")
        driver.execute_script("arguments[0].click();", reward_btn)
        logger.info(f"已点击每日签到弹窗奖励按钮(JS 兜底): [{reward_text}]")
    # 诊断：点击后弹窗文本（若变为“签到中…”说明 Vue 处理器已执行）
    # 注意：这里只等一下下（0.3s）——新版 Cap「点击验证」组件点奖励后约 1s 出现，
    # 窗口很短，必须尽快交给 trigger_cap_widget 去点它；诊断输出延后不影响正确性。
    try:
        import time as _t
        _t.sleep(0.3)
        log_sign_modal_diagnostic(driver, "点击奖励按钮后")
        log_browser_console_errors(reward_btn.parent)
    except Exception:
        pass
    return True


def _cap_widget_state(driver: WebDriver):
    """读取 <cap-widget> 内部状态（'initial'/'solving'/'solved'/None=不存在）。"""
    widgets = driver.find_elements(By.CSS_SELECTOR, "cap-widget")
    if not widgets:
        return None
    try:
        return driver.execute_script(
            "var w=arguments[0]; if(!w.shadowRoot) return 'no-shadow';"
            "var c=w.shadowRoot.querySelector('.captcha');"
            "return c ? (c.getAttribute('data-state') || 'initial') : 'no-cap';",
            widgets[0])
    except Exception:
        return "unknown"


def _wait_frames(driver: WebDriver, frames: int = 3, timeout_ms: int = 1500) -> None:
    """等浏览器真正产出一两帧。

    Cap 的 behavior 采集用 IntersectionObserver 记录 `.captcha-trigger` 首次可见时间
    （trace.vis）。如果点击早于该回调，会触发 strong flag `bh_too_fast`。等几帧再点，
    可让 IO 先把 vis 记下来。
    """
    try:
        driver.set_script_timeout(timeout_ms / 1000)
        driver.execute_async_script(
            "var done=arguments[0],n=0;"
            "(function f(){ if(++n>=%d) return done(1); requestAnimationFrame(f); })();" % frames)
    except Exception:
        time.sleep(0.15)


def _cap_widget_press(driver: WebDriver, selector: str = "cap-widget") -> None:
    """对 <cap-widget> 做一次更接近真人的按压。

    规避 Cap behavior 的几个非强信号（叠加多了也会到阈值）：
    - 分 3 段移动进目标（≥1 个 move 落在 30px 内，避免 bh_warp_click）；
    - 移动采样 < 6 个，跳过直线/多项式轨迹判定；
    - 落点偏离中心 8px（避免 bh_center_hit）；
    - 按住 120ms（press dwell > 8ms，避免 bh_instant_press）。
    """
    w = driver.find_element(By.CSS_SELECTOR, selector)
    try:
        (ActionChains(driver)
            .move_to_element_with_offset(w, -40, -20).pause(0.18)
            .move_by_offset(30, 17).pause(0.16)
            .move_by_offset(18, 6).pause(0.10)
            .click_and_hold().pause(0.12).release()
            .perform())
    except Exception as e:
        logger.debug(f"拟人按压失败（退回元素点击）: {type(e).__name__}: {e}")
        ActionChains(driver).move_to_element(w).click_and_hold().pause(0.12).release().perform()


def trigger_cap_widget(driver: WebDriver, timeout: int = 30) -> bool:
    """触发新版签到验证码 Cap.js 的 <cap-widget>（初始态文案「点击验证」）。

    关键：这是「点击验证」型工作量证明组件，必须收到一次**真实鼠标点击**才会
    POST cap.rainyun.cn/<id>/challenge → 本地算 PoW → 提交 token。自动化里没人点
    它就会永远卡在「正在签到」，签到请求也永远不会发出（这是此前所有失败的真正原因）。
    这里轮询 widget 状态：未完成就真实点击唤醒；已 solved 则直接返回。
    返回 True 表示找到过 cap-widget 并已处理（不代表一定成功，最终以签到状态为准）。
    """
    end = time.time() + timeout
    saw_widget = False
    last_click = 0.0
    while time.time() < end:
        state = _cap_widget_state(driver)
        if state is None:
            # widget 还没出现；稍等（点奖励后需要一两秒才挂载）
            time.sleep(1)
            continue
        saw_widget = True
        if state in ("solved", "success", "done"):
            logger.info(f"Cap 验证组件已完成（state={state}）")
            return True
        if state in ("error", "invalid", "failed"):
            logger.warning(f"Cap 验证组件进入错误态（state={state}）")
            break
        now = time.time()
        # 每 2.5s 最多点一次（避免重复点击打断解题）
        if now - last_click >= 2.5:
            try:
                if last_click == 0.0:
                    # 首次点击前先让 IO 记录 vis，避免 bh_too_fast
                    _wait_frames(driver)
                    time.sleep(0.35)
                _cap_widget_press(driver)
                last_click = now
                logger.info(f"已点击 Cap 验证组件「点击验证」（state={state}）")
            except Exception as e:
                logger.warning(f"点击 Cap 验证组件失败: {type(e).__name__}: {e}")
        time.sleep(1)
    final_state = _cap_widget_state(driver)
    logger.info(f"Cap 验证组件结束（最终 state={final_state}）")
    try:
        text = driver.execute_script(
            "var w=document.querySelector('cap-widget'); if(!w||!w.shadowRoot) return '';"
            "var c=w.shadowRoot.querySelector('.captcha'); return c ? (c.innerText||'').slice(0,300) : '';")
        if text:
            logger.info(f"Cap 验证组件文案: {text}")
    except Exception:
        pass
    return saw_widget


# 雨云自家 Cap.js 验证码的站点 key（前端模块 44464：VUE_APP_CAP_SITE_KEY || "d70bd4ba88"）
CAP_SITE_KEY = "d70bd4ba88"
CAP_API_ENDPOINT = f"https://cap.rainyun.cn/{CAP_SITE_KEY}/"

# 在页面里自建一个 <cap-widget>（高 z-index，盖在站点「人机验证」弹窗之上）。
_CAP_SELF_SOLVE_INIT_JS = r"""
window.__ryCapToken = null;
window.__ryCapErr = null;
var old = document.getElementById('ry-cap-host');
if (old) old.remove();
var host = document.createElement('div');
host.id = 'ry-cap-host';
host.style.cssText = 'position:fixed;left:20px;top:20px;z-index:2147483647;background:#fff;padding:10px;border:2px solid #f0ad4e;';
var w = document.createElement('cap-widget');
w.id = 'ry-cap-widget';
w.setAttribute('data-cap-api-endpoint', arguments[0]);
w.setAttribute('data-cap-lang', 'zh-cn');
w.setAttribute('data-cap-i18n-initial-state', '点击验证');
w.setAttribute('data-cap-i18n-solved-label', '完成验证');
w.addEventListener('solve', function (e) {
  try { window.__ryCapToken = (e.detail && e.detail.token) || ''; } catch (x) { window.__ryCapErr = String(x); }
});
w.addEventListener('error', function (e) {
  try { window.__ryCapErr = 'widget-error: ' + JSON.stringify(e.detail); } catch (x) { window.__ryCapErr = 'widget-error'; }
});
host.appendChild(w);
document.body.appendChild(host);
return true;
"""

# 用页面自己的 axios 实例（Vue.prototype.$http）提交任务——自动带上 X-CSRF-Token / RYS 头。
_CAP_SUBMIT_TASK_JS = r"""
var done = arguments[arguments.length - 1];
var token = window.__ryCapToken;
if (!token) { done({ok: false, error: 'no cap token'}); return; }
var payload = {task_name: arguments[0], reward: arguments[1], cap_token: token};
var vm = document.getElementById('app') && document.getElementById('app').__vue__;
if (vm && vm.$http) {
  vm.$http.post('/user/reward/tasks', payload).then(function (r) {
    done({ok: true, via: 'vue.$http', status: r.status, data: r.data});
  }).catch(function (e) {
    done({ok: false, via: 'vue.$http', error: String(e),
          resp: e && e.response ? {status: e.response.status, data: e.response.data} : null});
  });
  return;
}
// 兜底：按 axios 拦截器的规则自己拼请求头
var csrf = '';
try { csrf = localStorage.getItem('X-CSRF-Token') || ''; } catch (x) {}
var rys = String((window.fea || 0) + (Date.now() / 1000));
fetch('https://api.v2.rainyun.com/user/reward/tasks', {
  method: 'POST',
  credentials: 'include',
  headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'RYS': rys},
  body: JSON.stringify(payload)
}).then(function (r) {
  return r.text().then(function (t) { done({ok: r.ok, via: 'fetch', status: r.status, body: t.slice(0, 500)}); });
}).catch(function (e) { done({ok: false, via: 'fetch', error: String(e)}); });
"""


def _cap_state_of(driver: WebDriver, selector: str):
    """读取指定 <cap-widget> 元素内部状态（'initial'/'solving'/'solved'/None=不存在）。"""
    elements = driver.find_elements(By.CSS_SELECTOR, selector)
    if not elements:
        return None
    try:
        return driver.execute_script(
            "var w=arguments[0]; if(!w.shadowRoot) return 'no-shadow';"
            "var c=w.shadowRoot.querySelector('.captcha');"
            "return c ? (c.getAttribute('data-state') || 'initial') : 'no-cap';",
            elements[0])
    except Exception:
        return "unknown"


def _dump_cap_instr(driver: WebDriver) -> None:
    """把捕获到的 Cap instrumentation 消息落到 captcha_debug/，供离线复算 blockedBy。"""
    time.sleep(0.5)  # 等 fetch 响应的 clone().text() promise 落地
    try:
        msgs = driver.execute_script("return window.__capInstrMsgs || []")
    except Exception as e:
        logger.debug(f"[cap-instr] 读取失败: {e}")
        return
    if not msgs:
        logger.warning("[cap-instr] 未捕获 instrumentation 消息")
        return
    try:
        os.makedirs("captcha_debug", exist_ok=True)
        path = os.path.join("captcha_debug", "cap_instr_msgs.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(msgs, fh, ensure_ascii=False, indent=2)
        logger.info(f"[cap-instr] 已保存 {len(msgs)} 条消息到 {path}")
    except Exception as e:
        logger.warning(f"[cap-instr] 保存失败: {e}")
    for m in msgs[-3:]:
        logger.info(
            f"[cap-instr] blocked={m.get('blocked')} reason={m.get('blockReason')} "
            f"early={m.get('early')} d_len={m.get('d_len')}")
        if m.get("diag"):
            try:
                logger.info(f"[cap-instr] diag={json.dumps(m['diag'], ensure_ascii=False)[:600]}")
            except Exception:
                pass
    try:
        red = driver.execute_script("return window.__capRedeemLog || []")
    except Exception:
        red = []
    if red:
        try:
            os.makedirs("captcha_debug", exist_ok=True)
            with open(os.path.join("captcha_debug", "cap_redeem_log.json"), "w",
                      encoding="utf-8") as fh:
                json.dump(red, fh, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"[cap-instr] 保存 redeem 日志失败: {e}")
        for r in red[-2:]:
            logger.info(f"[cap-instr] redeem status={r.get('status')} {r.get('u')} "
                        f"body={(r.get('body') or '')[:800]}")


def solve_cap_and_submit(driver: WebDriver, task_name: str = "每日签到",
                         reward: str = "point", timeout: int = 40):
    """绕过站点「人机验证」弹窗：自建 Cap widget 解题，再用页面自己的 axios 提交任务。

    背景（2026-12-02 实测）：点奖励后站点会挂载 .cap-captcha-dialog，但内部 <cap-widget>
    不渲染（BModal 的 shown 未触发），于是 cap.rainyun.cn 的 challenge 和
    POST /user/reward/tasks 永远不会发出。Cap 组件库本身已注册
    （customElements.get('cap-widget') === true），所以可以自己建一个 widget 解题。

    返回 (ok, detail)。成功时会刷新页面，让后续的「已完成」状态核验能看到结果。
    """
    try:
        defined = driver.execute_script(
            "return !!(window.customElements && window.customElements.get('cap-widget'));")
    except Exception:
        defined = False
    if not defined:
        logger.warning("Cap 组件库未注册，无法自建 widget")
        return False, {"error": "cap-widget not defined"}

    driver.execute_script(_CAP_SELF_SOLVE_INIT_JS, CAP_API_ENDPOINT)
    logger.info("站点 Cap 弹窗未渲染，已自建 Cap 组件（点击验证）")

    token = None
    last_click = 0.0
    deadline = time.time() + timeout
    while time.time() < deadline:
        token = driver.execute_script("return window.__ryCapToken || '';")
        err = driver.execute_script("return window.__ryCapErr || '';")
        if err:
            logger.warning(f"自建 Cap 组件报错: {err}")
            _dump_cap_instr(driver)
            return False, {"error": err}
        if token:
            break
        state = _cap_state_of(driver, "#ry-cap-widget")
        now = time.time()
        # 每 3s 最多点一次，避免重复点击打断解题
        if state not in ("solved", "success", "done") and now - last_click >= 3:
            try:
                if last_click == 0.0:
                    _wait_frames(driver)
                    time.sleep(0.35)
                _cap_widget_press(driver, "#ry-cap-widget")
                last_click = now
                logger.info(f"已点击自建 Cap 组件（state={state}）")
            except Exception as e:
                logger.debug(f"点击自建 Cap 组件失败: {type(e).__name__}: {e}")
        time.sleep(0.5)

    if not token:
        logger.error(f"自建 Cap 组件 {timeout}s 内未取得 token")
        _dump_cap_instr(driver)
        return False, {"error": "token timeout"}

    logger.info(f"已取得 Cap token（len={len(token)}），提交签到任务")
    try:
        res = driver.execute_async_script(_CAP_SUBMIT_TASK_JS, task_name, reward)
    except Exception as e:
        logger.error(f"提交签到任务失败: {type(e).__name__}: {e}")
        return False, {"error": str(e)}

    logger.info(f"签到提交结果: {res}")
    data = res.get("data") if isinstance(res, dict) else None
    ok = bool(res and (res.get("ok") or (isinstance(data, dict) and data.get("code") == 200)))
    if not ok:
        return False, res

    # 刷新页面，让 run() 后续对「每日签到」卡片的核验看到最新状态
    try:
        url = driver.current_url
        driver.get(url)
        time.sleep(2)
    except Exception as e:
        logger.debug(f"提交后刷新页面失败（忽略）: {e}")
    return True, res


def click_daily_sign_dialog_action(driver: WebDriver) -> bool:
    """兼容旧交互：在每日签到/转盘弹窗内点击确认签到；新版弹窗则点击奖励按钮。"""
    # 新版弹窗：点击奖励按钮（500 积分 / 抽奖券）后触发验证码
    if driver.find_elements(By.XPATH, XPATH_CONFIG["DAILY_SIGN_MODAL"]):
        return click_daily_sign_reward_button(driver, timeout=1)
    for dialog in driver.find_elements(By.XPATH, SIGN_DIALOG_XPATH):
        try:
            if not dialog.is_displayed():
                continue
            dialog_text = re.sub(r"\s+", " ", (dialog.get_attribute("innerText") or dialog.text or "")).strip()
            if not any(marker in dialog_text for marker in ("每日签到", "转盘")):
                continue
            for action in dialog.find_elements(By.XPATH, SIGN_DIALOG_ACTION_XPATH):
                try:
                    if action.is_displayed() and action.is_enabled():
                        action_text = re.sub(r"\s+", " ", (action.get_attribute("innerText") or action.text or "")).strip()
                        action.click()
                        logger.info(f"已点击每日签到弹窗确认按钮: [{action_text}]")
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


def read_current_points(ctx: RuntimeContext, timeout: int = 15) -> int | None:
    """读取页面显示的当前剩余积分"""
    selectors = (XPATH_CONFIG["POINTS_BY_LABEL"], XPATH_CONFIG["POINTS_HEADER"])

    def _find_points_element(driver):
        for xpath in selectors:
            for element in driver.find_elements(By.XPATH, xpath):
                try:
                    if element.is_displayed():
                        raw_text = element.get_attribute("textContent") or element.text or ""
                        digits = re.findall(r"\d+", raw_text)
                        if digits:
                            return int("".join(digits))
                except Exception:
                    continue
        return False

    try:
        return WebDriverWait(ctx.driver, timeout, poll_frequency=0.5).until(_find_points_element)
    except Exception as e:
        logger.warning(f"获取积分信息失败: {e}")
        return None


def run():
    ctx = None
    driver = None
    temp_dir = None
    debug = False
    success = False  # 跟踪签到是否成功，用于设置退出码
    try:
        # 从环境变量读取配置
        timeout = int(os.environ.get("TIMEOUT", "15"))
        max_delay = int(os.environ.get("MAX_DELAY", "90"))
        user = os.environ.get("RAINYUN_USER", "")
        pwd = os.environ.get("RAINYUN_PWD", "")
        # GitHub Action 无状态
        debug = True
        # 自动检测运行环境：Linux 上默认走 CI/容器分支（可用 RAINYUN_FORCE_LINUX=1 覆盖），
        # Windows 本机走 Edge 分支。
        linux = os.environ.get("RAINYUN_FORCE_LINUX") == "1" or sys.platform.startswith("linux")

        # 检查必要配置
        if not user or not pwd:
            logger.error("请设置 RAINYUN_USER 和 RAINYUN_PWD 环境变量")
            return

        logger.info(f"━━━━━━ 雨云签到 v{APP_VERSION} ━━━━━━")

        delay = random.randint(0, max_delay)
        delay_sec = random.randint(0, 60)
        # 可选：随机延迟（可用于避免集中请求）
        # logger.info(f"随机延时等待 {delay} 分钟 {delay_sec} 秒")
        # time.sleep(delay * 60 + delay_sec)
        
        logger.info("初始化 ddddocr")
        ocr = ddddocr.DdddOcr(ocr=True, show_ad=False)
        det = ddddocr.DdddOcr(det=True, show_ad=False)
        
        logger.info("初始化 Selenium")
        driver = init_selenium(debug=debug, linux=linux)

        # 不再注入 stealth.min.js！
        # 实测对照：不注入 stealth 的裸会话 3/3 签到成功（API 全 200），
        # 注入 stealth.min.js 的会话全部 403。stealth 是为 puppeteer 设计的指纹伪造脚本，
        # 修改 navigator 等属性的方式（Object.defineProperty + getter 特征）反而成了
        # 雨云自家验证码(cap.rainyun.cn)的检测标记——「反检测脚本被反检测」。
        # Edge/Chrome 原生会话本身就能过无感放行，什么都不注入才是最优解。

        # 诊断钩子（RAINYUN_API_HOOK=1 时启用）：抓取所有 API 请求/响应，便于定位 403。
        if os.environ.get("RAINYUN_API_HOOK") == "1":
            try:
                driver.execute_cdp_cmd(
                    "Page.addScriptToEvaluateOnNewDocument", {"source": _API_HOOK_JS})
                logger.info("[api-hook] 已注入 API 抓包脚本")
            except Exception as e:
                logger.warning(f"[api-hook] 注入失败: {e}")

        # Cap instrumentation 探针数据：总是注入，失败时落到 captcha_debug/ 以便离线复算。
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument", {"source": _CAP_INSTR_HOOK_JS})
            # 关键：清掉 Cap instrument iframe 里 ChromeDriver 注入的 cdc_ 全局，
            # 否则 blockChecks 的 `*_Array/_Promise/_Symbol` 后缀扫描会直接判自动化。
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument", {"source": _CDC_STRIP_CAP_FRAME_JS})
        except Exception as e:
            logger.debug(f"[cap-instr] 注入失败（忽略）: {e}")
        
        wait = WebDriverWait(driver, timeout)
        temp_dir = tempfile.mkdtemp(prefix="rainyun-")
        ctx = RuntimeContext(
            driver=driver,
            wait=wait,
            ocr=ocr,
            det=det,
            temp_dir=temp_dir
        )

        # 进行登录
        logged_in = do_login(ctx, user, pwd)
        if not logged_in:
            logger.error("登录失败，任务终止")
            return

        logger.info("正在转到赚取积分页")
        open_reward_page(ctx, timeout)
        ensure_page_active(ctx.driver, "赚取积分页")

        if not wait_daily_sign_section_ready(ctx, timeout):
            logger.warning(f"赚取积分页首次加载未检测到每日签到模块，尝试刷新重试 (URL: {ctx.driver.current_url})")
            ctx.driver.refresh()
            dismiss_modal_confirm(ctx.driver, 2.0)
            if not wait_daily_sign_section_ready(ctx, timeout):
                raise Exception(f"赚取积分页加载超时：未找到每日签到模块 (URL: {ctx.driver.current_url})")

        start_points = read_current_points(ctx, timeout=timeout)
        if start_points is not None:
            logger.info(f"签到前积分: {start_points} | 约为 {start_points / POINTS_TO_CNY_RATE:.2f} 元")

        header_text = get_daily_sign_header_text(ctx.driver)
        logger.info(f"每日签到模块当前文案: [{header_text}]")

        # 站点资质门槛（2026-12-10 改版）：签到前必须绑定手机号与微信。
        # 未绑定时奖励按钮是 disabled，硬点不会有任何效果，后续会误报「cap-widget not defined」。
        # 这里提前识别并给出可执行的提示，而不是走完整个交互再抛一个看不懂的错误。
        bind_tip = detect_daily_sign_bind_required(ctx.driver)
        if bind_tip:
            raise Exception(
                f"每日签到被站点要求先完成账号绑定（提示：{bind_tip}）。"
                "这是雨云 2026-12 新增的账户资质门槛（短信/微信验证），自动化无法代办；"
                "请到 https://app.rainyun.com/account/settings/email-phone 绑定手机号"
                "（以及微信）后再运行。"
            )

        # 0. 拟人预热：刚登录完立即点击签到是典型机器人特征，容易被风控直接拒掉
        #    （表现为点奖励按钮后长时间不弹验证码 iframe、且 /user 返回 403）。
        #    做少量随机滚动/停顿让行为更像真人，降低风控评分。
        try:
            ctx.driver.execute_script(
                "window.scrollTo(0, 0); window.scrollTo(0, Math.floor(document.body.scrollHeight/3));"
            )
            time.sleep(random.uniform(1.5, 3.0))
            ctx.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(random.uniform(1.0, 2.5))
            ctx.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(random.uniform(0.5, 1.2))
            logger.info("已执行拟人滚动预热")
        except Exception as e:
            logger.debug(f"拟人预热失败（忽略）: {e}")

        # 1. 先检查“每日签到”模块内部是否已经显示完成状态
        done_pattern = detect_daily_sign_done_pattern(ctx.driver)
        if done_pattern:
            logger.info(f"今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程")
            success = True
            return

        # 2. 寻找并点击“每日签到”模块内的领取按钮
        original_window_handle = ctx.driver.current_window_handle
        window_handles_before_click = set(ctx.driver.window_handles)
        try:
            earn = find_daily_sign_claim_button(ctx, timeout)
            btn_text = re.sub(r"\s+", " ", (earn.get_attribute("innerText") or earn.text or "").strip())
            logger.info(f"点击每日签到按钮: [{btn_text}]")
            try:
                if earn.is_displayed():
                    earn.click()
                else:
                    logger.warning("每日签到按钮在当前布局中不可见，改用 JS 触发点击事件")
                    ctx.driver.execute_script("arguments[0].click();", earn)
            except Exception:
                ctx.driver.execute_script("arguments[0].click();", earn)
        except TimeoutException:
            done_pattern = detect_daily_sign_done_pattern(ctx.driver)
            if done_pattern:
                logger.info(f"今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程")
                success = True
                return
            header_text = get_daily_sign_header_text(ctx.driver)
            card_text = get_daily_sign_card_text(ctx.driver)
            button_details = get_daily_sign_button_diagnostic(ctx.driver)
            logger.error(f"每日签到按钮定位失败诊断: header_text=[{header_text}], card_text=[{card_text[:180]}], candidates=[{button_details}]")
            raise Exception("未找到每日签到领取按钮，且每日签到模块未显示已签到状态")

        logger.info("处理验证码")
        iframe_entered = False
        try:
            switch_to_new_window_if_opened(ctx.driver, window_handles_before_click)
            log_sign_modal_diagnostic(ctx.driver, "点击卡片按钮后")
            try:
                # 旧流程：点卡片后若直接弹腾讯 iframe 验证码（短超时探测）
                switch_to_visible_captcha_frame(ctx.driver, timeout=4)
                iframe_entered = True
            except TimeoutException:
                # 新版前端：点击“去签到”后先弹“每日签到”弹窗，需点奖励按钮才触发验证码
                if not click_daily_sign_reward_button(ctx.driver, timeout=max(8, timeout)):
                    raise
                # 【关键】新版验证码是 Cap.js 的 <cap-widget>「点击验证」：
                # 点奖励后 ~1s 出现，必须真实点击它才会发起 challenge 并解题；一旦错过窗口
                # （或长时间等待后弹窗被关），就再也点不到了。所以这里必须【立刻】处理，
                # 不能先去做 8s 的 iframe 探测。实测：点它后 1~2s 内签到完成。
                cap_handled = trigger_cap_widget(ctx.driver, timeout=8)
                if cap_handled:
                    logger.info("已处理 Cap 验证组件（点击验证）")
                else:
                    try:
                        # 兼容旧版：极短探测一次验证码 iframe
                        switch_to_visible_captcha_frame(ctx.driver, timeout=3)
                        iframe_entered = True
                    except TimeoutException:
                        # 2026-12-02 实测：站点会挂载「人机验证」弹窗，但内部 <cap-widget>
                        # 经常不渲染（BModal 的 shown 未触发），challenge / submit 永不发出。
                        # Cap 组件库本身已注册，这里自建 widget 解题并直接提交任务。
                        ok, detail = solve_cap_and_submit(ctx.driver)
                        if not ok:
                            raise Exception(f"自建 Cap 组件解题/提交失败: {detail}")
                        logger.info("已通过自建 Cap 组件完成签到提交")
                        cap_handled = True
            if iframe_entered and not process_captcha(ctx):
                logger.error(f"验证码重试次数过多，任务失败。当前页面状态: {ctx.driver.current_url}")
                raise Exception("验证码识别重试次数过多，签到失败")
        except TimeoutException:
            # 诊断：风控拦截时常见“DOM 里只有占位 iframe + /user 403”，把现状打出来便于复盘。
            # 注意：腾讯新版本可能改用非 iframe 渲染（console 有验证码日志但无 tcaptcha iframe），
            # 这里把页面里「所有 iframe」与「疑似验证码元素」全部打出来。
            try:
                all_frames = ctx.driver.find_elements(By.TAG_NAME, "iframe")
                frame_desc = []
                for f in all_frames:
                    try:
                        s = f.size or {}
                        frame_desc.append(
                            f"id={f.get_attribute('id')} src={str(f.get_attribute('src'))[:60]} "
                            f"{s.get('width')}x{s.get('height')}")
                    except Exception:
                        continue
                logger.warning(f"未检测到可见验证码 iframe；页面全部 iframe ({len(all_frames)}): {frame_desc}")
                # 疑似验证码元素（div 渲染的验证码）
                suspects = ctx.driver.execute_script(
                    "return Array.from(document.querySelectorAll('iframe, [id*=\"tc\"], [class*=\"tcaptcha\"], [class*=\"captcha\"]'))"
                    ".slice(0, 20).map(function(e){return e.tagName+'#'+e.id+'.'+String(e.className).slice(0,50)})")
                logger.warning(f"疑似验证码元素: {suspects}")
                try:
                    os.makedirs("captcha_debug", exist_ok=True)
                    with open(os.path.join("captcha_debug", "page_no_iframe.png"), "wb") as fh:
                        fh.write(ctx.driver.get_screenshot_as_png())
                    logger.info("已保存无 iframe 现场截图 captcha_debug/page_no_iframe.png")
                except Exception as e:
                    logger.debug(f"保存现场截图失败: {e}")
            except Exception:
                logger.warning("未检测到可见验证码 iframe，已检查签到弹窗，继续核验签到状态")
        finally:
            ctx.driver.switch_to.default_content()

        # 3. 验证码处理后，确认“每日签到”模块确实变为完成状态（或积分增加）
        # 雨云自家验证码(cap.rainyun.cn)对低风险会话是「无感放行」：根本不弹点选题，
        # 点完奖励等 20-40s 自动通过（实测 30s 内 API 全 200、签到完成）。
        # 所以这里轮询久一点（40s），避免把成功误判为失败。
        done_pattern = wait_daily_sign_done_pattern(ctx.driver, timeout=40)
        time.sleep(2)
        current_points = read_current_points(ctx, timeout=timeout)

        # 若签到在新窗口完成但状态/余额只同步回主页面，再到主页面补做一次核验。
        if not done_pattern and (current_points is None or start_points is None or current_points <= start_points):
            try:
                if original_window_handle in ctx.driver.window_handles and ctx.driver.current_window_handle != original_window_handle:
                    ctx.driver.switch_to.window(original_window_handle)
                    done_pattern = wait_daily_sign_done_pattern(ctx.driver, timeout=3)
                    current_points = read_current_points(ctx, timeout=3)
            except Exception as e:
                logger.debug(f"主页面签到状态回查失败: {e}")

        if current_points is not None:
            earned_info = ""
            if start_points is not None and current_points >= start_points:
                earned_info = f" (本次获得 +{current_points - start_points} 积分)"
            logger.info(f"当前剩余积分: {current_points}{earned_info} | 约为 {current_points / POINTS_TO_CNY_RATE:.2f} 元")

        if not done_pattern:
            header_text = get_daily_sign_header_text(ctx.driver)
            if start_points is not None and current_points is not None and current_points > start_points:
                logger.info("检测到积分已增加，确认签到成功！")
            else:
                logger.error(f"签到后状态校验未通过，每日签到模块文案仍为: [{header_text}]")
                # 走到这里说明 Cap 验证/提交没有成功（站点弹窗或自建组件都可能），
                # 把 instrumentation 与 /redeem 原始响应留下来便于定位。
                _dump_cap_instr(ctx.driver)
                raise Exception(f"验证码处理后未检测到每日签到完成状态 (当前模块文案: {header_text})")
        else:
            logger.info(f"每日签到完成确认（模块状态：{done_pattern}）")

        logger.info("任务执行成功！")
        success = True
        
    except Exception as e:
        logger.error(f"脚本执行异常终止: {e}")

    finally:
        # === 清理资源 ===

        # 0. 诊断钩子：关闭浏览器前先 dump API 日志
        if driver and os.environ.get("RAINYUN_API_HOOK") == "1":
            dump_api_log(driver)

        # 1. 关闭浏览器
        if driver:
            try:
                driver.quit()
            except Exception:
                pass

        # 2. 获取所有日志内容
        log_content = log_capture_string.getvalue()

        # 3. 发送通知
        logger.info("正在发送通知...")
        send("雨云签到", log_content)

        # 4. 释放内存
        log_capture_string.close()
        if temp_dir and not debug:
            shutil.rmtree(temp_dir, ignore_errors=True)

        # 5. 设置退出码：成功=0，失败=1（让 GitHub Actions 真实反映结果）
        if success:
            sys.exit(0)
        else:
            sys.exit(1)


if __name__ == "__main__":
    run()
