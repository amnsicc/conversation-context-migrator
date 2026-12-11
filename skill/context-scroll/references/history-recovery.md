# 原文核对

只处理明确授权的本地 JSONL 日志。conversation_history.py prepare --sessions-root <目录> --thread <来源UUID> --end-ref <绝对路径#L行号> --report <新报告>。read --report <报告> --chunk <序号> 后按实际返回 ack --report <报告> --chunk <序号> --token <ack_token>。多段日志用 review --kind overlap，压缩用 compaction，附 --report 与 --note。缺口须先取得用户范围决定，review --kind partial 并保存原话定位。check 加 --thread、--end-ref 和必要的 --partial。ack 只表示流程记录。压缩摘要不能代替原文，未适配的日志格式须披露。
