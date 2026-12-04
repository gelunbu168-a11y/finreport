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
finreport parse ./sample.htm --ticker MSFT --market us --period FY2025
finreport ingest ./sample.pdf --ticker 600519 --market cn --period FY2024
finreport ingest ./download_manifest.json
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

## 环境变量

- `FINREPORT_HOME`：状态根目录，缺省为项目根目录。
- `DOCPARSE_ARELLE_CACHE`：可选 Arelle 缓存覆盖，缺省 `store/arelle_cache`。
- `DOCPARSE_VLM_BASE_URL` / `DOCPARSE_VLM_MODEL` / `DOCPARSE_VLM_REASONING_EFFORT`：VLM 配置。
- `DOCPARSE_VLM_API_KEY`：仅本地懒加载使用，由服务环境注入，绝不写入仓库。
- `FINREPORT_LLM_BASE_URL` / `FINREPORT_LLM_API_KEY` / `FINREPORT_LLM_MODEL` / `FINREPORT_LLM_REASONING_EFFORT`：LLM 显式联调配置；可回退读取同名 `DOCPARSE_VLM_*`。

## 验收

```bash
ruff check src tests scripts
pytest -q
python scripts/verify_multi_industry.py
python scripts/verify_llm_classify.py /path/to/report.htm --ticker MSFT --period FY2026 --llm-reasoning-effort none
```

`verify_multi_industry.py` 需要本地已入库数据（`store/finreport.db`）；`verify_llm_classify.py` 为手工 LLM 端点联调，必须先在环境中配置 `FINREPORT_LLM_BASE_URL` 与 `FINREPORT_LLM_API_KEY`（或对应 `DOCPARSE_VLM_*`），命令本身不含明文密钥。
