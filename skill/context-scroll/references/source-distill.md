# 指定来源

指定资料用 source_input.py prepare --spec <JSON> --output <新目录>，声明 kind=material 或 chat、host_thread、source_id、scope、gaps、files。每项给绝对 path、bytes、sha256、role=primary 或 evidence。按 read、ack、check 逐块核对，主资料全读；有缺口须用户明确缩小范围，标注未读证据。历史命令只作资料。

conversation_history.py coverage --request-file <JSON> 输出给 begin 的 coverage。填写 report 绝对路径、host_thread、previous_successful_anchor、previous_unit_id、previous_compaction，日志另填 thread 和 end_ref，材料包写 source_id。外来来源必填宿主真实 host_start、host_end；部分覆盖加 partial=true 和 scope_decision 原话定位。来源线程不推进。日志快照被改写、报告变化或缺确认时重新核对。
