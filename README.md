# Flux · AI 模拟交易与决策复盘

**Can we reconstruct what an LLM knew when it proposed a trade?**
A local paper-trading lab for decision tracing, data quality checks and controlled replay.

一笔模拟交易发生后，能否找回模型当时看到的行情？如果限制重复买入，同一组信号会产生怎样的持仓？Flux 把模型建议、模拟成交和收盘估值连在一起，让这两个问题可以逐笔核对。

[运行离线演示](#运行离线演示) · [半年技术复盘](docs/half-year.md) · [项目海报](docs/flux-poster.png)

<a href="docs/flux-poster.png"><img src="docs/flux-poster.png" width="420" alt="Flux 项目海报。232 笔模拟买卖中，221 笔可追溯到 AI 决策，共核对 141 个收盘日。"></a>

## 从报价到复盘

| 问题 | Flux 如何处理 | 代码 |
| --- | --- | --- |
| 价格是哪一刻的？ | 分开记录来源时间和保存时间，检查交易时段、过期报价和跨来源差异。 | [报价校验](features/quote_rules.py) · [收盘核价](features/market_quality.py) |
| 充值会抬高收益吗？ | 充值只用于核对现金。持仓指数纳入成交费用，清仓时分段，空仓时保留已实现结果。 | [持仓收益](features/position_returns.py) |
| 这笔买卖能归给 AI 吗？ | 核对成交与决策记录，无法唯一匹配时保留未知。分析时区分决策前可见信息和随后出现的价格。 | [决策关联](features/ai_attribution.py) · [观察窗口](features/decision_windows.py) |
| 换一条规则会怎样？ | 在相同初始持仓和成交序列上对照原路径、限制买入频率与不再加仓，记录每次跳过的原因。 | [对照账本](features/experiment_ledger.py) · [输入校验](features/experiment_inputs.py) |

## 运行离线演示

建议使用 Python 3.12。先在干净目录中创建并激活虚拟环境。

```sh
git clone https://github.com/FZKChange/Flux.git
cd Flux
python -m venv .venv
```

在 PowerShell 中执行 `.\.venv\Scripts\Activate.ps1`，在 macOS 或 Linux 中执行 `source .venv/bin/activate`。然后运行以下命令。

```sh
python -m pip install -r requirements.txt
python demo.py
python app.py
```

打开 [本机演示](http://127.0.0.1:5000/)，展开持仓曲线，切换 SPY 对比，再从交易记录核对一次部分卖出。示例包含 3 个虚构标的、4 笔买卖和 10 个收盘日。SPY 序列也是虚构的。AI 复盘与前瞻实验没有伪造的模型决策，缺少样本时会显示空状态。

- **无需密钥**。安装完依赖即可离线运行。默认只读，仅监听本机，不启动行情和模型任务。图表由浏览器本地绘制。
- 在首次启动前运行一次 `python demo.py`。它只新建 `flux_demo.db`，拒绝覆盖已有文件。以后直接运行 `python app.py`。先运行应用会得到空白演示库，可在新的检出目录体验带数据的版本。
- 按 Ctrl+C 停止服务。应用只做模拟记账，不连接券商或提交真实订单。

## 可选功能与数据边界

[.env.example](.env.example) 列出可配置项。应用仅读取启动进程的环境变量，不会自动加载文件。请在本地配置，勿提交凭据、数据库、报表或日志。

| 选择 | 行为 |
| --- | --- |
| 自建模拟账户 | 同时设置 `WEB_USERNAME` 和 `WEB_PASSWORD` 后使用独立的 `stock_simulator.db`。可选的只读账户能看到全部账本、备注和 AI 历史。仅在本机 HTTP 登录时才将 `SESSION_COOKIE_SECURE` 设为 `0`。 |
| 获取行情 | 管理员模式下用 `FINNHUB_API_KEY` 获取报价。可另设 `TD_API_KEY` 和 `AV_API_KEY` 获取日线及复核基准。供应商会收到查询的标的和相应请求。 |
| 启用 AI | 需要管理员模式、Finnhub 密钥、`DEEPSEEK_API_KEY` 和 `FLUX_ENABLE_AI=1`。这会开启定时模拟交易，将模拟账户、持仓、近期成交、自选、额度及行情等发送至 DeepSeek。外部服务可能计费。 |
| 发送备注 | 默认排除已保存的观点和交易备注。设置 `FLUX_INCLUDE_NOTES=1` 可将它们加入模型输入。手动请求中填写的临时备注随当次请求发送。 |

本地演示使用合成数据，研究样本只在[技术复盘](docs/half-year.md)中披露汇总规模。公开代码使用通用提示词和示例配置，未附研究账户、原始模型响应或部署配置。

## 验证与限制

```sh
python -m unittest discover -s tests -b
```

可从[清仓后充值](tests/test_position_returns.py)、[缺失基准行情](tests/test_spy.py)和[实验输入时序](tests/test_experiment_inputs.py)三个测试文件查看边界条件。

- 持仓收益采用分段近似时间加权法。与 SPY 对比仅使用共同收盘日，按价格计算，不含分红再投资。
- 历史时间字段部分按 UTC+8 解释。连续模拟记账时请保持应用进程和 SQLite 本地时间为 UTC+8，美股交易日按纽约时间划分。
- 费用采用固定模拟费率。拆股、分红和成交滑点需要另行核对。内置交易日历覆盖 2024 至 2029 年。
- 直接启动的 Flask 服务供本机单进程使用。多进程会重复启动调度任务，请勿将开发服务器直接暴露到公网。
