---
name: douban-weread
description: 在豆包工作中把截图、书名或书单批量查到豆瓣和微信读书，按用户要求同步想读和书架。
---

# Douban-Weread

用当前对话识图一次，按顺序去重，每批最多 20 本。只传书名 `title` 和看清的 `author`、`isbn`，不猜。用户给出豆瓣图书详情链接时可传 `douban_url` 并省略书名。

沿用云端私有启动器或已配置的环境，将 JSON 数组序列化后通过标准输入一次交给 `.venv/bin/python -m douban_weread.doubao_batch`。不把用户文字拼入 shell。默认只读，明确要求同步才加 `--apply`。仅查微信读书加 `--weread-only`，提供 ISBN 或书名和作者。只复查或补标豆瓣加 `--douban-only`，不重跑微信读书。

`choose` 时请用户选版本，只重发该书原始字段和所选 `subject_id`。分别报告两侧状态和链接，最后标注识图来源。一侧失败保留另一侧结果。豆瓣 403 标为「豆瓣暂不可用，想读待核对」，不猜原因、不重试。保留已核实的原状态。微信读书 `not_found` 表示暂未匹配，`submitted_unverified` 表示已提交尚未核实。禁止把查询或提交当作写入成功。

日常只调用一次批量入口，不逐本执行、不展开书架和原始响应、不打印凭证。
