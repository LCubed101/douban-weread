# 豆包工作批量入口

宿主一次识图，整批提交 JSON。命令只返回逐本结果，书架和原始响应留在进程内。每次最多 20 本，默认只读。用已配置的环境运行，凭证不要放进命令参数、书单或仓库。

```bash
.venv/bin/python -m douban_weread.doubao_batch <<'JSON'
[{"title":"夜晚的潜水艇","author":"陈春成","isbn":"9787542669964"}]
JSON
```

- 仅查微信读书可用 `douban-weread weread batch --timing`，或给上面的模块命令加 `--weread-only --timing`。两者使用同样的标准输入，不访问豆瓣，不接受 `--apply`。提供准确 ISBN 或书名和作者。只有书名时可先用 `douban-weread weread search "书名"` 查看候选。
- 仅复查豆瓣时加 `--douban-only`，完全跳过微信读书。明确授权后才加 `--apply` 补标，仍需通过历史、同作品版本和已有状态检查。
- 双平台同步使用 `--apply`。**两侧可以分别成功**。部分失败时只处理待核对项，不重跑已完成的书。全局 `DOUBAN_DRY_RUN` 开启时拒绝写入。

## 版本与状态

图片中看不清的字段留空。用户指定豆瓣版本可传 `douban_url`，例如 `[{"douban_url":"https://book.douban.com/subject/35005045/"}]`。如附带书名、作者、ISBN，仍要核对。多个版本返回 `choose`，只重发用户选中的那一本原始字段及 `subject_id`。待选或无效选择不触发同步。

豆瓣公开搜索和详情串行访问，不附带登录凭证。遇到 403、418 或 429，暂停本批受限的请求。搜索受限时仍可核对用户明确指定的详情链接。详情受限后跳过本批后续豆瓣查询，`douban_error.skipped=true` 表示没有再次发请求。保留失败阶段、分类及 HTTP 状态。想读操作单独做鉴权与回读。查不到、被拒绝、写入未核实须分开显示。

豆瓣查不到或暂不可用时，微信读书可根据原输入独立核对，标记 `weread_source=input`。仅当校验码有效的 ISBN 精确一致、已提供的书名和作者均一致且版本可读，才允许独立加架。未核实的指定链接不能授权写书架。已确定豆瓣版本时，想读受阻也可继续微信读书精确匹配。保留原有的严格版本匹配和下架检查。

| 微信读书状态 | 含义 |
|---|---|
| `matched` / `alternative` | 同版已匹配 / 仅找到同作品其他版本，后者不自动加架 |
| `not_found` / `unavailable` | 本次未安全匹配 / 已找到但当前不可读 |
| `insufficient_metadata` / `needs_confirmation` | 缺少书目证据 / 版本仍需核实 |
| `catalog_unavailable` / `lookup_error` | 查询配置不可用 / 本次查询失败 |
| `shelf_adapter_unavailable` / `shelf_check_failed` | 已匹配，书架组件不可用 / 写前核对失败，未提交 |
| `already_on_shelf` / `added_verified` | 原已在架 / 写入成功且已回读 |
| `present_verified` | 写入应答不确定，回读已在架 |
| `submitted_unverified` / `write_unverified` | 已提交尚未核实 / 写入结果不确定，勿盲目重试 |

## 微信读书配置与耗时

查询优先用微信读书 CLI 的官方 Gateway 客户端。可设置 `WEREAD_API_KEY`，或只在私有启动器指定 `WEREAD_API_KEY_FILE` 指向已有的单行密钥文件（权限 600）。可用 `WEREAD_SKILL_VERSION` 指定已安装的官方技能版本。有明确配置但不可用时，不切换账号。两项密钥配置均未提供时，才使用已安装并登录的 `weread-omni` CLI 查询。书架操作始终需要 Omni，须与查询使用同一用户的账号。

每批缓存成功的搜索和详情。微信读书查询可与下一本豆瓣查询重叠。只读时首个候选单独核对，其余微信读书详情最多并发 3 个，仍按搜索顺序判定；`--detail-workers 1` 可切回串行。这个参数不控制豆瓣。写模式中微信详情串行，两端写操作不并发。

只读时可加 `--timing`，输出 `results`、`weread_provider`、`elapsed_seconds`、`stages`、`weread_search_cache_hits` 和 `weread_detail_cache_hits`。分段时间按请求累加，实际耗时看 `elapsed_seconds`。未加选项时保留原数组格式。
