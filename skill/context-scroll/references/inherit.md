# 继承预检和读取计划（S2）

通过 `inheritance.py --project <接收项目> --thread <UUID>` 使用以下动作。

- `discover --request-file <JSON> --output <新目录>` 冻结登记目录元数据。指定入口是已登记单元的绝对路径，
  `project_roots` 补充允许扫描的反向和独立项目。缺失、版本冲突和未完成事务都报告在该范围内。
- `page --preflight <目录> [--cursor <游标>]` 返回固定页。单卡超限保持未交付，
  预算累计完整响应和重发。同页重发会新增实际交付记录。未知预算下，
  `page --approval-file <JSON>` 只接受绑定返回的 preflight_hash、page_id、
  delivery_label、unknown_items 及用户原话和定位的批准。
  `ack-page --preflight <目录> --receipt-file <JSON>`
  接收 `page_id`、`preflight_hash`、`instruction_ref` 和布尔 `processed`。
  为收到并声明处理的页保留两类状态。程序测试的 ack 标记 SYNTHETIC。
- `status --preflight <目录>` 返回已扫描、已交付、调用方声明处理和未交付范围，实际响应计入预算。
  所报预算使用当前有效观测和本次响应前累计入账的开销。本次响应写入同一账本，计入下次预算。
  预算不足以返回详细总览或报告时，返回精简诊断，完整清单留在冻结目录。
- `tiers --preflight <目录> --tiers-file <JSON>` 接收绑定 `preflight_hash` 的
  `tiers` 对象。三档各含 `unit_reads` 和 `material_entries`。
  条目用机器 `item_id`。读项使用 `read_option: {mode, range}`。材料还带
  `decision: read/skip` 与具体 `reason`。可直接对比各档预算。
- `select --preflight <目录> --selection-file <JSON> --context-file <JSON>` 接收
  `preflight_hash`、`tiers_hash`、档位 `tier`、原指令定位 `instruction_ref`、原文
  `user_text` 与 `add/remove`。同读法的坐标交叠会合并。删除用 item_id 整项删除，
  或附准确读法和范围做局部扣除。入口变更需新预检。结果绑定范围、各来源哈希、预算和用户原话。

已知来源无法扫描时，`unavailable_sources` 保留路径、原因和事务阻塞状态。即使确认了全部现有页，
状态仍不能为 complete。未处理完整候选时，`partial_acceptance` 必须绑定当前预检哈希、
完整的 `unprocessed_pages` 及有缺口时按报告顺序列出的 `unscanned_roots`，附原话与定位。
普通不可扫描来源可以按明确同意的部分范围继续，档位和计划保留缺口并标为 partial。来源事务状态
无法确认时暂停依赖选择，恢复并重新预检后再选择。最终选择所需的信息来自已交付并声明处理的页。

三档在可供选择前核对读项实际范围，包括合并后被较大范围覆盖的原始读项。候选材料的有界成本必须绑定
源哈希、目标模型、读法与范围，写明方法。`estimated` 另需记录非空估算假设。材料 `exact_text`
还需匹配预检已核实的计数器 ID，以及此前提取的 `range_evidence`。该记录绑定源哈希和请求读法，
包含提取器、解析后的实际范围及源总行数或总页数。可由 `extract_text` 生成，并通过
`estimate_text(..., extraction=...)` 附到计数结果。精确成本只覆盖具备此范围记录的文本提取。

预检还将提取器与登记的读取路径扩展名和已知媒体类型核对，并要求有登记字节数。
UTF-8 源的总行数不得大于源字节数，这一上界不用于压缩 DOCX 或 PDF 的坐标。
这些核对只用元数据，实际选档仍复核源范围。依据不足或与材料属性冲突时按 unknown 和空上下界交付。
顶层卡片和各登记副本适用同一规则，登记原件保持原样。旧预检若含不符合现行检查的成本需重新准备。
明确知情接受 unknown 时，`risk_acceptance` 绑定当前预检、scope_hash 及具体 unknown_items，
附原话与定位。预算不足仍返回待决定。

预检不发送正文，提取或计数只用作本地范围核对和估算。实际交付、读取回执、自动登记工作流属于 S3。
