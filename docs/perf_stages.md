# 分阶段耗时报告

样本为本机固定六份真实财报；每次 `force=True` 全新解析，缺省使用独立临时 home。
计时单位为秒；`note_map` 为附注地图构建，`read_query` 为 search + trace。

| 公司 | 格式 | ingest | pdf_parse | xbrl_parse | db_write | note_map | brief | read_query | 质量 | units/facts/views |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| MSFT | inline_xbrl | 6.88 | 0.0 | 3.27 | 0.45 | 0.14 | 0.1 | 0.01 | WARNING | 2263/1869/3 |
| AAPL | inline_xbrl | 2.41 | 0.0 | 1.4 | 0.17 | 0.06 | 0.06 | 0.01 | WARNING | 939/1242/3 |
| JPM | inline_xbrl | 16.49 | 0.0 | 6.3 | 1.66 | 0.54 | 0.47 | 0.01 | WARNING | 8576/8442/3 |
| KO | inline_xbrl | 4.85 | 0.0 | 2.53 | 0.41 | 0.12 | 0.07 | 0.01 | WARNING | 1844/2804/3 |
| 600519 | pdf | 1.2 | 0.86 | 0.0 | 0.23 | 0.05 | 0.05 | 0.01 | WARNING | 143/0/0 |
| 01810 | pdf | 1.69 | 1.21 | 0.0 | 0.37 | 0.06 | 0.03 | 0.01 | WARNING | 415/0/0 |

## 优化前后对比（同一批样本）

| 公司 | ingest 前 → 后 | 最大瓶颈阶段 前 → 后 | 总阶段耗时 前 → 后 |
| :--- | :--- | :--- | :--- |
| MSFT | 6.84 → 6.88 | xbrl_parse: 3.32 → 3.27 | 3.93 → 3.97 |
| AAPL | 2.27 → 2.41 | xbrl_parse: 1.34 → 1.4 | 1.58 → 1.7 |
| JPM | 16.84 → 16.49 | xbrl_parse: 7.42 → 6.3 | 10.65 → 8.98 |
| KO | 4.96 → 4.85 | xbrl_parse: 2.72 → 2.53 | 3.28 → 3.14 |
| 600519 | 55.04 → 1.2 | pdf_parse: 54.73 → 0.86 | 55.03 → 1.2 |
| 01810 | 12.06 → 1.69 | pdf_parse: 11.68 → 1.21 | 12.05 → 1.68 |

## 冷解析 / 热缓存对比（同一批样本）

| 公司 | 基线 ingest | 优化后冷解析 | 优化后热缓存 |
| :--- | :--- | :--- | :--- |
| MSFT | 6.84 | 11.34 | 6.88 |
| AAPL | 2.27 | 3.4 | 2.41 |
| JPM | 16.84 | 25.68 | 16.49 |
| KO | 4.96 | 5.38 | 4.85 |
| 600519 | 55.04 | 57.63 | 1.2 |
| 01810 | 12.06 | 14.23 | 1.69 |

## 质量告警与查询失败

- MSFT: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- AAPL: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- JPM: quality=WARNING checks=XBRL-PARSE-001, XBRL-ROLE-WARN, XBRL-VERIFY-001 read_error=-
- KO: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- 600519: quality=WARNING checks=PDF-DIGIT-001 read_error=-
- 01810: quality=WARNING checks=PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001 read_error=-

## 定位结论与未采纳方案

- 最大瓶颈：PDF `page.find_tables()` 的 `use_layout=True` ONNX 布局分析（600519 143 页占 54.73s / 55.04s）；XBRL 主要耗时在 Arelle `Session.run` → `inlineXbrlDiscover`。
- 已实施：`parse_pdf` 按文件哈希 + 页码 + PyMuPDF 版本缓存最终表格结果；冷解析保持原提取规则，重复解析热缓存命中，units/text/tables/诊断指纹逐字节一致。
- 未采纳：`use_layout=False` 虽快 ~5 倍，但改变 6 页表格分组与表头；Arelle `validate=False` 输出和耗时均无变化；多进程并行更慢。
