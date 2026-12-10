# 豆包工作批量入口

宿主识别一次截图，一次性提交 JSON 书单。命令只输出紧凑的逐本结果。微信读书完整书架只在执行进程中读取，书架内容不会进入宿主上下文。

使用已有云端账号配置运行。默认只读，实际同步要显式传入 `--apply`。

```bash
set -a
source ./.env
set +a
.venv/bin/python -m douban_weread.doubao_batch <<'JSON'
[{"title":"变量","author":"何帆"}]
JSON
```

写入时在模块名后加 `--apply`。每次最多 20 本。可选字段 `author`、`isbn` 留空或省略，ISBN 应取自图片证据。查到多个精确标题候选时，返回 `choose` 和选项。收到用户选择后，仅重发那一本的原始字段并加上选中的 `subject_id`。命令会重新查询并验证选择。

书架结果 `added_verified` 表示写入应答成功且写后快照含有该 ID。`already_on_shelf` 表示写前已存在。`submitted_unverified` 表示收到成功应答，暂未从快照核实。`present_verified` 表示写入应答未确认，但已从最新书架核实存在。只对可读且精确匹配的微信读书版本尝试写入。

建议宿主只展示待选条目、逐本状态、书籍链接和识图来源。对照测量同类图书任务的豆包额度差值，另记命令调用次数和端到端耗时。

追加 `--timing` 可对只读批量调用输出分段耗时与次数。豆瓣分搜索页和详情页，微信读书分搜索调用和详情调用。该选项输出包含 `results`、`elapsed_seconds` 和 `stages` 的 JSON 对象。未加选项时保留原数组格式。

每批复用已成功读取的微信读书详情。计时模式下，`weread_detail_cache_hits` 是本批跳过的重复详情请求数。

只读复测可加 `--detail-workers 3`。首个候选单独查询，其余详情最多同时请求 3 个，按原顺序交给匹配逻辑。默认串行。开启并发后，分段秒数是请求时长之和，墙钟耗时看 `elapsed_seconds`。

豆瓣查询失败时，`douban_error` 提供失败阶段、错误分类和可用的 HTTP 状态码，便于区别查询失败和未匹配。
