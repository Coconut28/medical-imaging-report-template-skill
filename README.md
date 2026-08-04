# 国际权威胸部影像报告模板来源包

检索日期：2026-08-04

## 来源与筛选口径

- 胸部 CT、胸部 X 光：采用 RSNA RadReport 官方结构化报告模板库。RadReport 是 RSNA 发布的报告模板库，模板详情通过官方 API 下载；每个模板保存为 `*.json` 原始元数据和 `*.html` 模板正文。
- 全身 PET/CT：采用 RSNA RadReport 中直接匹配的 `PET-CT Oncologic` 模板，并补充 SNMMI/EANM 官方 FDG PET/CT 肿瘤成像指南 PDF，以及 Journal of Nuclear Medicine 的 oncologic FDG PET/CT reporting guidance PDF。
- 未纳入胸部专科下的 MRI、超声、介入操作、HCC screening、Fleischner 指南等非目标模态或非报告模板条目。

## 文件夹

- `胸部CT/`：13 个 RSNA RadReport 胸部 CT 相关模板，含普通胸部 CT、增强/非增强、PE、ILD、COVID、肺肿块、肺静脉等。
- `胸部X光/`：16 个 RSNA RadReport 胸部 X 光相关模板，含 2 views、PICC、结核、COVID 及多语言胸片模板。
- `全身PETCT/`：1 个 RSNA RadReport PET/CT 肿瘤模板，另有 2 份 SNMMI/EANM/JNM 报告相关权威 PDF。
- `胎儿MRI/`：1 个 RSNA RadReport 胎儿脑 MRI 模板，另有 ISUOG 2023 胎儿 MRI 实践指南 PDF 和 ACR-SPR 胎儿 MRI Practice Parameter 官方预览 HTML。

第二轮扩展检索已在每个模态下建立 `补充资料/`，收集不止报告模板本身、但能帮助构建模板的指南、共识、结构化报告建议、评分/分类系统、开放全文和官方入口。每个 `补充资料/补充资料索引.md` 标明了可直接用于模板构建的资料，以及命令行下载受限但仍值得人工复核的来源入口。

每个模态文件夹内的 `source-index.json` 记录模板 ID、标题、语言、TLAP endorsement 状态、官方 URL 和本地文件名。

## 根目录辅助文件

- `RSNA_RadReport_license.pdf`：RadReport 模板许可证。
- `RadReport_API_chest_search.json`：胸部关键词检索结果。
- `RadReport_API_NM_search.json`：核医学专业检索结果，用于确认 PET/CT 直接匹配项。
- `RadReport_API_fetal_search.json`：胎儿 MRI 关键词检索结果，用于确认 RSNA 直接匹配项。
- `download_authoritative_templates.mjs`：本次下载脚本，保留用于复现。

## 主要官方入口

- RSNA RadReport: https://www.radreport.org/
- RSNA RadReport API documentation: https://www.radreport.org/developers
- SNMMI/EANM FDG PET/CT tumour imaging guideline page: https://snmmi.org/Web/Clinical-Practice/Procedure-Standards/Standards/EANM%20SNMMI%20FDG-PET-CT-guidelines-for-tumour-imaging.aspx
- Reporting Guidance for Oncologic 18F-FDG PET/CT Imaging: https://jnm.snmjournals.org/content/54/5/756
- ISUOG updated fetal MRI practice guideline: https://www.isuog.org/resource/updated-isuog-practice-guidelines-performance-fetal-magnetic-resonance-imaging.html
- ACR-SPR fetal MRI practice parameter: https://gravitas.acr.org/PPTS/GetDocumentView?docId=89
