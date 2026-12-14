# Context Scroll 融合候选使用说明

临时验证包解压后，可用本机 Python 运行 `installer/install.py install --home <隔离home> --output <新凭据目录>`。保留 `installation.json`。用 `installer/install.py uninstall --receipt <凭据>` 回退。实际公共 Hook 信任由用户在客户端审核，安装命令只登记 Hook。

在明确调用 `$context-scroll 整理` 后，确认宿主、覆盖和增量前驱，普通整理可在当前轮开工，Hook 回执用于报告实际观测，由两位检查官分别核对正文与其他归属产出。看到待批准小结后，明确放行才发布。长期监控由 `$context-monitor` 独立管理。

在明确调用 `$context-scroll 继承` 后，指定正式接手或历史单元，说明当前任务。程序先算入口项目和关联项目的目录预算，模型读原 Markdown 后提三档，程序再分别计算正文与材料开销。选择时可以同时点名增删材料或缩小范围，程序按最终范围复算。逐项交付确认后登记关系。预算、来源、范围或事务状态变化时先停在相应决定点。

直接文字与字幕可按批准范围返回。图片、页图、抽帧及委托摘要需要实际工具交付证据。参阅包内 `skill/context-scroll/references/inherit.md` 和 `source-distill.md`。

建议使用已有 Python 3.11 或更新版。PDF 提取需要本地 pypdf，视频探测和字幕提取使用 ffprobe/ffmpeg。目标模型窗口和自然压缩阈值以可核对的当前观测为准。程序遇未知成本按实际风险门禁处理。
