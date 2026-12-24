# 旧档案升级

用户明确调用 `$context-scroll 升级档案` 时，在宿主项目使用同目录下的 `scripts/archive_upgrade.py`。当前支持旧阶段 0.2 和上下文单元协议 3.0。两种输入可以同批升级。项目已有新版目录时，预览会把仍在独立目录中的 3.0 档案列为补导来源，保留新版接手、固定单元、项目身份与已发布记录。预览和状态只读。升级调用不启动监控、整理、继承或压缩。

| 动作 | 参数 |
| --- | --- |
| 预览 | `python -B archive_upgrade.py --project <绝对宿主路径> preview` |
| 提交 | `python -B archive_upgrade.py --project <绝对宿主路径> apply --plan-file <完整预览 JSON> --approval-file <用户批准 JSON>` |
| 查看 | `python -B archive_upgrade.py --project <绝对宿主路径> status` |
| 恢复 | `python -B archive_upgrade.py --project <绝对宿主路径> recover --transaction <事务 ID> --mode complete`，或经用户明确决定选 `rollback` |

先报告发现了哪些档案、拟保留的稿件和材料、待补身份和截止点、旧目录退役安排。需要保存预览时把完整 JSON 存在档案外。批准文件含 `plan_hash`、用户原话定位 `message_ref`、用户原话 `user_text`。预览发生变化后重新取得批准。程序试验的批准和回执标 SYNTHETIC。

程序把原件和证据留在 `上下文维护/.升级/` 内。早期稿的新版表头保留旧 ID 及来源，旧正文按字节保全。原绝对路径和无法核实的旧关系保留为历史信息。项目目录提供统一检索入口。发生故障后先读状态，按明确决定继续或回退。不要手改 journal、baseline 或 receipts。

### 旧聊天的接续与补证

完成升级后，正常使用 `$context-scroll 整理` 和 `$context-scroll 继承`。在原聊天调用整理，若 store status 返回 `imported_predecessor`，读取其稿件作为上一版接手。覆盖里的 `previous_unit_id` 填该记录的 `import_id`，`previous_successful_anchor` 填已核实的 `cutoff_ref`。截止点缺失时写 null，使用 bootstrap 覆盖，保留 `history_sources`、`known_gaps` 及 `scope_confirmation`，明确本轮范围。首次成功发布后用普通新版前驱。

想在原聊天接续 0.2 的已发布接手，同时先保留旁边的 3.0 目录，可用 preview --keep-early。这个预览转换项目共用的 0.2 目录登记及各条可核实的 0.2 正式前驱，保留独立 3.0 目录。转换共用登记需要用户明确确认这一预览。完成后按当前聊天的 imported_predecessor 建新版批次，并记录保留独立旧目录的指示。之后可执行普通 preview 补导 3.0。补导时与已有接手同 UUID 的早期稿会登记为历史单元，原有接手仍用于接续。

早期旧稿身份未知时仍可按新版范围选读。证据到手后，用 `preview --bindings-file <JSON>` 预览绑定，键为导入 ID，值含 `thread_id`、`identity_ref`、`message_ref`、`user_text`。只有核实精确截止时才提供 `cutoff_ref` 和 `cutoff_evidence`。绑定同样按预览批准并以 apply 执行。已有正式接手的聊天保留当前稿，补绑历史资料不替换它。

`preview --copied-from <原宿主绝对路径>` 用于验证完整的隔离副本。原宿主标记绑定在预览内容中。副本验证只在明确授权的隔离位置进行。
