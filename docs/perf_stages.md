# 分阶段耗时报告

样本为本机固定六份真实财报；每次使用独立临时 home 并 `force=True` 全新解析。
计时单位为秒；`note_map` 为附注地图构建，`read_query` 为 search + trace。

| 公司 | 格式 | ingest | pdf_parse | xbrl_parse | db_write | note_map | brief | read_query | 质量 | units/facts/views |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| MSFT | inline_xbrl | 6.84 | 0.0 | 3.32 | 0.36 | 0.14 | 0.1 | 0.01 | WARNING | 2263/1869/3 |
| AAPL | inline_xbrl | 2.27 | 0.0 | 1.34 | 0.13 | 0.05 | 0.05 | 0.01 | WARNING | 939/1242/3 |
| JPM | inline_xbrl | 16.84 | 0.0 | 7.42 | 1.63 | 0.91 | 0.65 | 0.04 | WARNING | 8576/8442/3 |
| KO | inline_xbrl | 4.96 | 0.0 | 2.72 | 0.36 | 0.12 | 0.07 | 0.01 | WARNING | 1844/2804/3 |
| 600519 | pdf | 55.04 | 54.73 | 0.0 | 0.18 | 0.05 | 0.06 | 0.01 | WARNING | 143/0/0 |
| 01810 | pdf | 12.06 | 11.68 | 0.0 | 0.26 | 0.06 | 0.04 | 0.01 | WARNING | 415/0/0 |

## 质量告警与查询失败

- MSFT: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- AAPL: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- JPM: quality=WARNING checks=XBRL-PARSE-001, XBRL-ROLE-WARN, XBRL-VERIFY-001 read_error=-
- KO: quality=WARNING checks=XBRL-PARSE-001, XBRL-VERIFY-001 read_error=-
- 600519: quality=WARNING checks=PDF-DIGIT-001 read_error=-
- 01810: quality=WARNING checks=PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001, PDF-TABLE-SKIP-001 read_error=-
