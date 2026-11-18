# 融合目录与事件协议（S1）

`incremental_v1` 项目的机器目录位于 `上下文维护/.状态/catalog.json`。目录使用
`inheritance-1`，项目身份由首次写入保存，对话身份使用 `project_id:canonical-uuid`。
中文项目和对话目录由结构化元数据生成。没有正式接手的聊天也可以登记。
双向关系保留各自的事件 ID，事件路径相对接收方聊天的 `.继承/events/`。
同项目出边可从项目目录查看。继承事务只更新接收方的对话目录。

候选元数据包含 `chat`（title、summary、tags、keywords）、`stage` 和
`handover`（summary、tags）、`materials`、`material_ids`、`topic_handling`
及 `source_refs`。材料版本用 `material_id` 和 `version_id` 标识。
保存的副本以归档根相对路径登记，并匹配 `save-material` 实际复制的字节及来源。
摘要、历史参与和有效状态分别记录。无依据时使用未知状态和说明。

## S1 登记边界

`Store.commit_inheritance(receipt, event_id, instruction)` 接受结构化实际交付回执，
`instruction` 包含 message_ref 和 user_text。先做目录扫描的调用方无需调用此接口。
来源回执包含 source_project_root，使用 source_unit_id 或
material_version（material_id、version_id）定位登记版本。delivery_ref 是绝对 JSON
路径，指向 `delivery-1` 证据，包含以下字段。

- receipt 为外层回执去掉 delivery_ref 后的完整对象
- receiver_thread、receiver_project 为获准接收身份
- approved_range 为获准范围，instruction_ref 对应实际原话定位
- payload_path 用于需要额外工具产物的交付方式

直接文本的部分范围用一基含端点行号，哈希包括实际选中行及原换行。
本接口校验版本和交付证据。真正的工具交付、选档流程与真实回执接线属于后续阶段。
已提交的同事件重试通过接收方记录及完成凭据核验，无需重读来源。新登记只接受能核实
的来源版本。人工构造的程序试验必须标明 SYNTHETIC。
