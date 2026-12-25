# 万事达卡汇率定时抓取（静态 JSON）

零成本方案：用 GitHub Actions 每天定时抓取万事达卡（Mastercard）消费币种兑人民币（CNY）的汇率，生成静态文件 `rates.json` 并自动提交。Android App 直接 `GET` 原始文件即可，无需自建服务器。

默认币种：`USD`、`JPY`、`EUR`、`GBP`、`HKD`、`TWD`、`KRW`。

> 实现说明：万事达官网旧接口 `/settlement/currencyrate/conversion-rate` 现已被 Akamai 以 403 拦截（纯标准库和 `curl_cffi` 都无法访问）。脚本改用官网货币换算页当前实际调用的同源接口 `/marketingservices/public/mccom-services/currency-conversions/conversion-rates`，并用 `curl_cffi` 模拟 Chrome 的 TLS/HTTP2 指纹；本地与 GitHub Actions 均可正常取数。

## 输出格式

```json
{
  "base": "CNY",
  "updatedAt": "2026-12-25T03:26:11Z",
  "rates": {
    "USD": { "rate": 6.6788, "fxDate": "2026-12-24" }
  }
}
```

- `rate`：1 单位该币种可兑换的人民币金额；
- `fxDate`：万事达卡给出的汇率生效日期；
- 某币种抓取失败时沿用上次旧值；全部失败时不写入文件并返回非零退出码；汇率完全没有变化时不改写文件，因此 Actions 不会产生空提交。

## 本地测试

```bash
python -m pip install -r requirements.txt
python fetch_rates.py
cat rates.json        # Windows PowerShell: Get-Content rates.json
```

## 部署到 GitHub（免费）

1. 在 GitHub 新建一个**公开**仓库（例如 `starwish-rates`；公开仓库的 Raw 地址才支持匿名访问）。
2. 在本目录初始化并推送：

```bash
git init
git add .
git commit -m "chore: init Mastercard rates fetcher"
git branch -M main
git remote add origin https://github.com/<你的用户名>/starwish-rates.git
git push -u origin main
```

3. 触发首次运行：打开仓库页面 → **Actions** → 左侧选择 **Update Mastercard Rates** → 点击 **Run workflow** → 分支选 `main` → 再次点击 **Run workflow**。
   - 也可以先在本地运行 `python fetch_rates.py` 生成 `rates.json` 一并提交。
   - 定时规则为 UTC 17:00 与 23:00（北京时间次日 01:00 与 07:00）；GitHub 定时任务可能有几分钟到几十分钟的延迟。
   - 提交由 `github-actions[bot]` 完成，提交信息带 `[skip ci]`，不会循环触发工作流。

## Android 端请求地址

```text
https://raw.githubusercontent.com/<你的用户名>/<仓库名>/main/rates.json
```

- jsDelivr 加速镜像（可选）：`https://cdn.jsdelivr.net/gh/<你的用户名>/<仓库名>@main/rates.json`
- Gitee 镜像（可选，当前仓库已同步）：`https://gitee.com/kelsuita/starwish-rates/raw/master/rates.json`

## 同步到 Gitee（可选）

工作流最后一步通过 Gitee OpenAPI v5 把 `rates.json` 同步到 Gitee 仓库，每次运行都会校验，内容一致时跳过，不会产生空提交：

1. 在 Gitee 新建一个公开仓库并生成私人令牌（Gitee「设置 → 安全设置 → 私人令牌」，勾选 `projects` 权限）。
2. 在 GitHub 仓库 **Settings → Secrets and variables → Actions → New repository secret** 添加名为 `GITEE_TOKEN` 的 Secret（值为 Gitee 令牌）。
3. 修改 `.github/workflows/update-rates.yml` 顶部 `env` 中的 `GITEE_REPO`、`GITEE_BRANCH`、`GITEE_PATH`；本仓库当前已配置为 `GITEE_REPO: kelsuita/starwish-rates`、`GITEE_BRANCH: master`、`GITEE_PATH: rates.json`。
4. 未配置 `GITEE_TOKEN` 或仓库仍为占位值时，同步步骤会打印提示并跳过，不影响 GitHub 侧运行。

## 文件说明

- `fetch_rates.py`：抓取脚本（依赖 `curl_cffi`）
- `requirements.txt`：Python 依赖
- `.github/workflows/update-rates.yml`：GitHub Actions 工作流
- `.github/scripts/sync_gitee.py`：Gitee 同步脚本（仅标准库）
- `rates.json`：生成的静态汇率数据
