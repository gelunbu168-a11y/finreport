# finreport

三市场财报一体化工具：一个包、三个独立动作模块 `fetch` / `parse` / `read`、一根极薄 `pipeline`，以及单 SQLite 库 `store/finreport.db`（7 张表）。

## 结构

```text
src/finreport/
├── fetch/     官方下载：SEC EDGAR / HKEX / 巨潮资讯
├── parse/     无损解析：tables / pdf / html / xbrl / quality / vlm / parser
├── read/      最小 Token 读取：note_map / statements / radar / brief / drill / compare
├── db.py      唯一 SQLite 单库：documents/units/units_fts/xbrl_facts/statement_views/notes/refs
├── llm_router.py 显式授权才启用：role 路由 / 语义分页 / 本地缓存 / 硬校验
├── pipeline.py ingest_file / ingest_manifest / run_company
└── cli.py      fetch / parse / ingest / run / read 统一命令
```

精度红线：原始文件按内容哈希存 `store/raw/<doc_id>/`；PDF 保留字体修复、康熙部首归一化、扫描/乱码页跳过表格、数字召回、页眉页脚与 bbox 去噪、跨页续表；HTML/iXBRL 保留 Arelle 隔离缓存、字节溯源、Presentation Linkbase 三表视图与数值一致校验；Read 保留 FTS5 繁简检索、TOC 防串页、EPS 不误缩、纯数学异动与 `trace` 溯源。

## 安装

要求 Python 3.12+。

```bash
git clone https://github.com/gelunbu168-a11y/finreport.git
cd finreport
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

`[dev]` 额外装 `pytest` 与 `ruff`；只要运行不带 dev 即可（`pip install -e .`）。

## CLI

stdout 全部为紧凑 JSON；错误 JSON 写 stderr；`--home` 覆盖 `FINREPORT_HOME`。

```bash
finreport fetch MSFT --years 2025,2026 --latest
finreport parse ./sample.htm --ticker MSFT --market us --period FY2025 --report-type quarterly
finreport ingest ./sample.pdf --ticker 600519 --market cn --period FY2024
finreport ingest ./store/downloads/US/MSFT/download_manifest.json
finreport run MSFT --years 2025,2026 --latest

finreport read filings --ticker MSFT
finreport read index MSFT --period FY2025
finreport read brief MSFT --period FY2025 --max-tokens 6000
finreport read map MSFT --period FY2025 --only-notes
finreport read search MSFT '公允价值变动'
finreport read note MSFT 7 --max-tokens 4000
finreport read pages 01810 270-279 --lazy-vlm --vlm-reasoning-effort none
finreport read trace MSFT f1
finreport read compare --ticker MSFT --years 2024,2025 --statement income
finreport read map MSFT --period FY2025 --importance high --category revenue_segment
finreport read classify MSFT --period FY2025 --llm-reasoning-effort none
finreport read section MSFT --period FY2025 --category revenue_segment --max-tokens 4000
```

`<target>` 支持 `doc_xxx` 或 `ticker` + `--period`。VLM 默认关闭；只有显式 `--lazy-vlm` 且存在 `DOCPARSE_VLM_API_KEY` 才补读指定页。LLM 默认关闭；只有显式 `--llm-route` 或 `read classify`，且环境变量存在密钥时才发起 HTTP。LLM 只做分类、路由、页段定位，不搬运数字；所有 Role ID 与 unit 边界均由确定性代码硬校验。绝不推导或伪造原始报表行。

SEC 的 R 报表默认不再下载（当前流程不消费它们）；确实需要时显式加 `finreport fetch MSFT --years 2025 --r-files`。`fetch` / `run` 不指定 `--out` 时按 `store/downloads/<市场>/<公司>/` 隔离，默认路径示例为 `store/downloads/US/MSFT/download_manifest.json`；旧版扁平 `store/downloads/download_manifest.json` 不再被读取。

## 版本变化与迁移（parser 1.1.2 / LLM prompt 1.1.0）

- 数据库不需要无条件删除：`notes` 缺失的新字段会在打开时幂等补齐，parser 版本变化会让旧文档自动走重新解析。只有确认库内数据不可信时才删除 `store/finreport.db`、`store/finreport.db-wal`、`store/finreport.db-shm`。
- 需要重新下载时，只删除受影响公司的 `store/downloads/<市场>/<公司>/` 子目录；**不要清空整个 `downloads/`**，其它公司已下载的文件可以继续复用。
- `download_manifest.json` 的每个 item 必须带 `path`，值为相对 manifest 所在目录的路径：SEC 是 `<期间>/raw/<文件名>`，巨潮/港交所是 `raw/<文件名>`。旧扁平清单缺少 `path`，需要对这些公司重新 `fetch` / `run`，不提供兼容兜底。
- 强制重解析会同时清空并按新 units 重建 `notes`/`refs`，不要再依赖旧的附注 ID 与引用编号。ZIP 输入的主报告按内容选择，XSD/linkbase 附件落到主 HTML 同目录供 Arelle 读取，原始 ZIP 单独留档。
- 手动 `parse` / 单文件 `ingest` 可用 `--report-type annual|quarterly` 指定报告类型。未指定时：新文档按既有规则默认 `annual`，缓存命中保留数据库已有类型（包括 `quarterly`）；显式传入 `annual` / `quarterly` 时会更新已有文档的类型。manifest ingest 仍按 SEC form 判定（`10-Q` → `quarterly`，其余 → `annual`）。
- PDF 表格布局识别（PyMuPDF `find_tables` 的 ONNX 通道）结果按文件哈希 + 页码 + PyMuPDF 版本缓存在 `store/table_cache/`；强制重解析会复用缓存，首次解析的提取规则与结果不变。分阶段耗时与前后对比见 `docs/perf_stages.md`。
- LLM Prompt 升至 1.1.0：分类输出明确要求 `unit_start/unit_end/title/category/importance/summary` 且按连续区间合并；iXBRL role 路由放开非标 role 候选，骨架按行数限流。旧 LLM 缓存自动失效。`scripts/verify_llm_classify.py` 在语义地图或分段为空时返回 1，不再假绿。

**退出码与结果字段**：`success` 只表示**流程是否完成**（`fetch` / `ingest` 无 `missing` / `failed` 条目）；`quality_status` 独立表示**数据质量是否通过**（`PASS` / `WARNING` / `FAIL`），`quality_checks` 给出非 PASS 检查的 `code` / `status` / `message` / `samples`（已限制检查数量、消息与样本长度）。新解析与缓存命中都返回同样的质量信息。`ingest` / `run` 的 JSON 额外包含 `ingested_count`、`missing_count`、`failed_count`、`success`、`quality_status`、`quality_failed`、`quality_failure_count`、`quality_warning_count` 和 `quality_checks`；`failed_count` 只统计下载/入库失败，不含质量失败，已完成入库的 item 仍是 `status=ingested`。CLI 在顶层 `success=false`、任何 item 的 `status` / `fetch_status` 为 `missing`、`failed`、`invalid_pdf`、`downloaded_with_errors`，或任何 `quality_status=FAIL` 时返回 **1**（即使部分成功）；`WARNING` 会显示告警原因，但正常完成时仍返回 **0**。缓存命中会补写 ticker / 市场 / 期间并返回 `quality_status` 与 `quality_checks`，`artifact_count` 统一为落库的 unit + fact + view 数量。

## 环境变量

- `SEC_USER_AGENT`：美股 `fetch` / `run` 必填，格式为 `机构或产品名/版本 (真实联系邮箱)`，例如 `MyResearch/1.0 (analyst@your-company.com)`。未配置或仍为旧占位 `contact@local-research.org` 时，会在发出任何 SEC 请求前报错并提示如何设置；仓库不保存任何用户邮箱。SEC 限速保持不变（每个请求后 0.15 秒）。
- `FINREPORT_HOME`：状态根目录，缺省为项目根目录。
- `DOCPARSE_ARELLE_CACHE`：可选 Arelle 缓存覆盖，缺省 `store/arelle_cache`。
- `DOCPARSE_VLM_BASE_URL` / `DOCPARSE_VLM_MODEL` / `DOCPARSE_VLM_REASONING_EFFORT`：VLM 配置。
- `DOCPARSE_VLM_API_KEY`：仅本地懒加载使用，由服务环境注入，绝不写入仓库。
- `FINREPORT_LLM_BASE_URL` / `FINREPORT_LLM_API_KEY` / `FINREPORT_LLM_MODEL` / `FINREPORT_LLM_REASONING_EFFORT`：LLM 显式联调配置；可回退读取同名 `DOCPARSE_VLM_*`。

## 验收

```bash
ruff check src tests scripts
pytest -q
python scripts/verify_multi_industry.py --samples-dir /path/to/samples
python scripts/profile_stages.py --samples-dir /path/to/samples --out docs/perf_stages.md
python scripts/verify_llm_classify.py /path/to/report.htm --ticker MSFT --period FY2026 --llm-reasoning-effort none
```

`verify_multi_industry.py` 不再依赖已入库数据，也不再清理固定的 `/tmp/finreport_multi_verify`：它每次使用独立临时 home（可用 `--home` 指定），结束后只清理自己创建的目录。需要本地样本根目录（参数 `--samples-dir` 或环境变量 `FINREPORT_SAMPLES_DIR`，缺省为仓库上一级 `data/`），其中包含下列六个文件：`US/MSFT/FY2026_10K/raw/msft-20260630.htm`、`US/AAPL/FY2026_10K/raw/aapl-20260926.htm`、`US/JPM/FY2025_10K/raw/jpm-20251231.htm`、`US/KO/FY2025_10K/raw/ko-20251231.htm`、`CN/600519/raw/600519_2024_annual.pdf`、`HK/01810/raw/01810_2025_annual.pdf`；也接受按文件名递归的扁平 `raw` 目录。自动化验收不发起真实 LLM/VLM 请求，也不下载市场数据；`verify_llm_classify.py` 是手工 LLM 端点联调，必须先在环境中配置 `FINREPORT_LLM_BASE_URL` 与 `FINREPORT_LLM_API_KEY`（或对应 `DOCPARSE_VLM_*`），命令本身不含明文密钥。`profile_stages.py` 用同一批固定样本分阶段计时（PDF / Arelle-XBRL / 数据库写入 / brief / read 查询），报告见 `docs/perf_stages.md`。
