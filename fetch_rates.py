#!/usr/bin/env python3
"""抓取万事达卡（Mastercard）每日汇率，输出静态文件 rates.json。

为什么不是纯标准库 + 旧接口？
- 旧接口 `/settlement/currencyrate/conversion-rate` 目前被 Akamai 拦截，固定返回 403
  （纯 urllib 与 curl_cffi 模拟浏览器指纹均无效），实际上已被官网弃用。
- 官网货币换算页现在调用同源接口：
  `/marketingservices/public/mccom-services/currency-conversions/conversion-rates`
  该接口同样受 Akamai Bot Manager 保护，纯标准库请求会 403；使用 curl_cffi
  模拟 Chrome 的 TLS / HTTP2 指纹后可正常返回。

输出格式（rates.json）：
{
  "base": "CNY",
  "updatedAt": "YYYY-MM-DDTHH:MM:SSZ",
  "rates": {
    "USD": { "rate": 7.1234, "fxDate": "YYYY-MM-DD" }
  }
}

容错策略：
- 先读取本地已有的 rates.json；
- 某个币种抓取失败时沿用旧值；
- 全部币种失败时跳过写入并以非零退出码结束；
- 汇率及 fxDate 与上次完全一致时不改写文件（GitHub Actions 因此不会产生空提交）。
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from curl_cffi import requests
except ImportError:  # pragma: no cover
    sys.stderr.write("[fatal] 缺少依赖 curl_cffi，请先执行: python -m pip install -r requirements.txt\n")
    raise SystemExit(2)


BASE_CURRENCY = "CNY"
# 默认抓取的消费币种：1 单位外币可兑换多少人民币
CURRENCIES: list[str] = ["USD", "JPY", "EUR", "GBP", "HKD", "TWD", "KRW"]

OUTPUT_PATH = Path(__file__).resolve().parent / "rates.json"

# 万事达官网当前使用的同源汇率接口（旧路径 /settlement/currencyrate/conversion-rate 已返回 403）
API_URL = (
    "https://www.mastercard.com/marketingservices/public/"
    "mccom-services/currency-conversions/conversion-rates"
)
# 官网简体中文「货币汇率计算器」页面：用于预热会话、获取 Akamai Cookie，并作为 Referer
REFERER_URL = (
    "https://www.mastercard.com/cn/zh/personal/get-support/"
    "currency-exchange-rate-converter.html"
)

# curl_cffi 的浏览器指纹，可选 chrome / chrome124 / chrome131 / safari / firefox 等
IMPERSONATE = "chrome"
REQUEST_TIMEOUT = 20
RETRY_DELAY_SECONDS = 1.0

API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": REFERER_URL,
    "Cache-Control": "no-cache",
}
PAGE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

FX_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _configure_stdio() -> None:
    """统一把日志输出为 UTF-8，避免 Windows 管道/重定向下中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


class FetchError(Exception):
    """单个币种抓取或解析失败。"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_session():
    """创建模拟浏览器指纹的会话，并访问官网换算页预热 Cookie（失败不致命）。"""
    session = requests.Session(impersonate=IMPERSONATE)
    try:
        resp = session.get(REFERER_URL, headers=PAGE_HEADERS, timeout=REQUEST_TIMEOUT)
        if resp.status_code >= 400:
            print(f"[warn] 预热页面返回 HTTP {resp.status_code}，继续尝试请求汇率接口", file=sys.stderr)
    except requests.RequestsError as exc:
        print(f"[warn] 会话预热失败（{exc}），继续尝试请求汇率接口", file=sys.stderr)
    return session


def parse_rate_payload(payload: Any, currency: str) -> tuple[float, str]:
    """从接口 JSON 中解析 conversionRate 与 fxDate。"""
    if not isinstance(payload, dict):
        raise FetchError(f"响应不是 JSON 对象: {str(payload)[:120]}")

    data = payload.get("data")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise FetchError(f"响应缺少 data 字段: {str(payload)[:160]}")

    if data.get("errorCode") or data.get("errorMessage"):
        raise FetchError(f"接口返回错误: {data.get('errorCode')} {data.get('errorMessage')}")

    resp_cur = str(data.get("transCurr") or "").upper()
    if resp_cur and resp_cur != currency:
        raise FetchError(f"响应币种不匹配: 期望 {currency}，实际 {resp_cur}")
    bill_cur = str(data.get("crdhldBillCurr") or "").upper()
    if bill_cur and bill_cur != BASE_CURRENCY:
        raise FetchError(f"响应目标币种不匹配: 期望 {BASE_CURRENCY}，实际 {bill_cur}")

    raw_rate = data.get("conversionRate")
    if raw_rate in (None, ""):
        raise FetchError("响应缺少 conversionRate 字段")
    try:
        rate = float(str(raw_rate).strip())
    except (TypeError, ValueError) as exc:
        raise FetchError(f"conversionRate 不是数字: {raw_rate!r}") from exc
    if not math.isfinite(rate) or rate <= 0:
        raise FetchError(f"conversionRate 数值非法: {raw_rate!r}")

    fx_date = data.get("fxDate")
    if not isinstance(fx_date, str) or not FX_DATE_RE.fullmatch(fx_date):
        raise FetchError(f"fxDate 格式非法: {fx_date!r}")

    return rate, fx_date


def fetch_rate(session_holder: list, currency: str) -> tuple[float, str]:
    """抓取单个币种兑 CNY 的汇率；遇到 403/429 或网络异常时重建会话重试一次。"""
    params = {
        "exchange_date": "0000-00-00",
        "transaction_currency": currency,
        "cardholder_billing_currency": BASE_CURRENCY,
        "bank_fee": "0",
        "transaction_amount": "1",
    }
    last_error = "未知错误"

    for attempt in (1, 2):
        try:
            resp = session_holder[0].get(
                API_URL,
                params=params,
                headers=API_HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestsError as exc:
            last_error = f"网络错误: {exc}"
        else:
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except Exception as exc:  # noqa: BLE001 - 响应体可能不是 JSON
                    last_error = f"响应不是合法 JSON: {exc}"
                else:
                    return parse_rate_payload(payload, currency)
            else:
                snippet = " ".join(resp.text.split())[:120]
                last_error = f"HTTP {resp.status_code}: {snippet}"
                # 4xx（除限流/风控外）通常重试也无意义
                if resp.status_code not in (403, 429):
                    break

        if attempt == 1:
            # Akamai 会话可能失效：换一个全新会话并重新预热后重试
            session_holder[0] = create_session()
            time.sleep(RETRY_DELAY_SECONDS)

    raise FetchError(last_error)


def load_existing(path: Path) -> dict[str, Any] | None:
    """读取已有的 rates.json；不存在或损坏时返回 None。"""
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] 读取已有 {path.name} 失败，将忽略旧值: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rates"), dict):
        print(f"[warn] 已有 {path.name} 格式不符合预期，将忽略旧值", file=sys.stderr)
        return None
    return data


def normalize_rates(raw: Any) -> dict[str, dict[str, Any]]:
    """筛选并规范化旧文件中的 rates 项，丢弃无效条目。"""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for currency, entry in raw.items():
        if not isinstance(currency, str) or not isinstance(entry, dict):
            continue
        rate = entry.get("rate")
        fx_date = entry.get("fxDate")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            continue
        if not math.isfinite(rate) or rate <= 0:
            continue
        if not isinstance(fx_date, str) or not FX_DATE_RE.fullmatch(fx_date):
            continue
        result[currency.upper()] = {"rate": float(rate), "fxDate": fx_date}
    return result


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON（UTF-8、LF 换行），避免中途失败留下半个文件。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".rates-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main() -> int:
    _configure_stdio()
    existing = load_existing(OUTPUT_PATH)
    old_rates = normalize_rates(existing.get("rates")) if existing else {}

    session_holder = [create_session()]

    fetched: dict[str, dict[str, Any]] = {}
    failed: list[str] = []
    for currency in CURRENCIES:
        try:
            rate, fx_date = fetch_rate(session_holder, currency)
        except FetchError as exc:
            failed.append(currency)
            print(f"[warn] {currency} 抓取失败: {exc}", file=sys.stderr)
            continue
        fetched[currency] = {"rate": rate, "fxDate": fx_date}
        print(f"[ok]   1 {currency} = {rate} {BASE_CURRENCY} (fxDate {fx_date})")

    if not fetched:
        print("[error] 所有币种抓取失败，保留原 rates.json 不写入。", file=sys.stderr)
        return 1

    # 合并结果：抓取成功的用新值，失败的沿用旧值，再保留旧文件中的其他币种
    merged: dict[str, dict[str, Any]] = {}
    for currency in CURRENCIES:
        if currency in fetched:
            merged[currency] = fetched[currency]
        elif currency in old_rates:
            merged[currency] = old_rates[currency]
            print(f"[keep] {currency} 沿用旧值 {old_rates[currency]['rate']} (fxDate {old_rates[currency]['fxDate']})")
    for currency in sorted(old_rates):
        if currency not in merged:
            merged[currency] = old_rates[currency]

    missing = [c for c in CURRENCIES if c not in merged]
    if missing:
        print(f"[warn] 以下币种既抓取失败又没有旧值，本次将缺失: {', '.join(missing)}", file=sys.stderr)

    unchanged = (
        existing is not None
        and bool(existing.get("updatedAt"))
        and existing.get("base") == BASE_CURRENCY
        and old_rates == merged
    )
    if unchanged:
        print("[info] 汇率与上次一致，无需改写 rates.json。")
        return 0

    payload = {
        "base": BASE_CURRENCY,
        "updatedAt": utc_now_iso(),
        "rates": merged,
    }
    write_json_atomic(OUTPUT_PATH, payload)
    print(
        f"[done] 已写入 {OUTPUT_PATH}（更新 {len(fetched)}/{len(CURRENCIES)} 个币种，"
        f"失败 {len(failed)} 个）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
