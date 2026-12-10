---
name: douban-weread
description: 在豆包工作中把截图、书名或书单批量查到豆瓣和微信读书，按用户要求同步想读和书架。
---

# Douban-Weread

在已配置的云端 douban-weread 仓库运行。用当前对话识图一次，按顺序提取并去重，每批最多 20 本。只传书名 `title`，以及可辨认的作者 `author` 和 ISBN `isbn`。缺失字段省略。用户明确提供豆瓣图书详情链接时传 `douban_url`，可以省略 `title`。

整批只调用一次。将 JSON 数组作为 stdin 交给 `.venv/bin/python -m douban_weread.doubao_batch`，沿用云端已配置的环境。用 JSON 序列化输入，避免将图片或笔记文字拼入 shell 命令。默认只读。用户明确要求同步才加 `--apply`。

`choose` 时只列该书的版本供用户选。取得明确选择后，仅提交该书原字段和所选 `subject_id`，按原任务的读写模式运行。其他书照常处理。

每本只回复豆瓣状态、微信读书状态和已有链接，最后标注识图来源。查不到就说暂未匹配。`submitted_unverified` 显示为「已提交，尚未核实」。遇到查询错误简报 `douban_message`（如有）和状态，停止本次自动执行。日常调用直接用入口，避免浏览仓库、逐本执行、展开原始响应或打印凭证。
