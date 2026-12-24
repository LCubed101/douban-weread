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

合著书可传 `[{"title":"百岁人生","authors":["琳达·格拉顿","安德鲁·斯科特"]}]`。也兼容原来的 `author` 字符串，例如「琳达·格拉顿、安德鲁·斯科特」。两个字段只用一个。合著名单逐人核对，顺序不限，不能仅凭一个重合姓名通过整份名单。中文名后明确的英文姓名括注可与中文名核对，若输入给出英文括注也要一致。

唯一匹配的豆瓣版本如有 ISBN，校验后以 `douban_isbn` 返回，同一版本信息传给微信读书和需要本机接力的任务。校验失败返回 `invalid_isbn`，两端都不写。书名含副标题的微信读书候选仍须通过原有的同版验证。

图片中看不清的字段留空。用户指定豆瓣版本可传 `douban_url`，例如 `[{"douban_url":"https://book.douban.com/subject/35005045/"}]`。如附带书名、作者、ISBN，仍要核对。多个版本返回 `choose`，只重发用户选中的那一本原始字段及 `subject_id`。待选或无效选择不触发同步。

豆瓣公开搜索和详情串行访问，不附带登录凭证。遇到 403、418、429 或 503，暂停本批受影响的请求。搜索受限时仍可核对用户明确指定的详情链接。详情受限后跳过本批后续豆瓣查询，`douban_error.skipped=true` 表示没有再次发请求。保留失败阶段、分类及 HTTP 状态。想读操作单独做鉴权与回读。查不到、被拒绝、写入未核实须分开显示。

豆瓣查不到或暂不可用时，微信读书可根据原输入独立核对，标记 `weread_source=input`。仅当校验码有效的 ISBN 精确一致、已提供的书名和作者均一致且版本可读，才允许独立加架。未核实的指定链接不能授权写书架。已确定豆瓣版本时，想读受阻也可继续微信读书精确匹配。保留原有的严格版本匹配和下架检查。

| 微信读书状态 | 含义 |
|---|---|
| `matched` / `alternative` | 同版已匹配 / 仅找到同作品其他版本，后者不自动加架 |
| `not_found` / `unavailable` | 本次未安全匹配 / 已找到但当前不可读 |
| `coming_soon` | 微信读书待上架。展示该书的 `deep_link`（如有），不提交书架，不计入在架数 |
| `insufficient_metadata` / `needs_confirmation` | 缺少书目证据 / 版本仍需核实 |
| `catalog_unavailable` / `lookup_error` | 查询配置不可用 / 本次查询失败 |
| `shelf_adapter_unavailable` / `shelf_check_failed` | 已匹配，书架组件不可用 / 写前核对失败，未提交 |
| `already_on_shelf` / `added_verified` | 原已在架 / 写入成功且已回读 |
| `present_verified` | 写入应答不确定，回读已在架 |
| `submitted_unverified` / `write_unverified` | 已提交尚未核实 / 写入结果不确定，勿盲目重试 |

## 微信读书配置与耗时

常规查询没有命中可读的精确版本，且有书名和校验有效的 ISBN 时，官方客户端会补查综合搜索的「待上架」分组。仅当分组明确、书目 ID 与详情一致、书名和 ISBN 精确匹配、已提供的作者通过核对且版本唯一时，才返回 `coming_soon`。仅凭 `soldout` 不能判断待上架。即使使用 `--apply` 也只展示该书的详情入口。仅用 Omni 查询时无法补查这个分组。

批量入口默认使用官方技能版本 `1.0.7`，可通过 `WEREAD_SKILL_VERSION` 指定版本。使用 `--timing` 时，补查耗时单列在 `stages.weread_coming_soon`。

查询优先用微信读书 CLI 的官方 Gateway 客户端。可设置 `WEREAD_API_KEY`，或只在私有启动器指定 `WEREAD_API_KEY_FILE` 指向已有的单行密钥文件（权限 600）。可用 `WEREAD_SKILL_VERSION` 指定已安装的官方技能版本。有明确配置但不可用时，不切换账号。两项密钥配置均未提供时，才使用已安装并登录的 `weread-omni` CLI 查询。书架操作始终需要 Omni，须与查询使用同一用户的账号。

每批缓存成功的搜索和详情。微信读书查询可与下一本豆瓣查询重叠。只读时首个候选单独核对，其余微信读书详情最多并发 3 个，仍按搜索顺序判定；`--detail-workers 1` 可切回串行。这个参数不控制豆瓣。写模式中微信详情串行，两端写操作不并发。

只读时可加 `--timing`，输出 `results`、`weread_provider`、`elapsed_seconds`、`stages`、`weread_search_cache_hits` 和 `weread_detail_cache_hits`。分段时间按请求累加，实际耗时看 `elapsed_seconds`。未加选项时保留原数组格式。

## 图片中的待上架书目

在已配对的私有会话和已授权的图片同步中使用 `--apply --track-pending`。该参数要求启用 `DOUBAN_EGO_HANDOFF=1`，不能与只读或仅豆瓣模式混用。选版后沿用原图的授权范围。没有这个参数，原行为不变。

批次只为官方待上架分组中通过版本核对的书生成一条签名回执 `release_handoff`。保留原来的台账，未匹配或查询失败的记录不会触发追踪。将 WR1 原样单独转发一次，若同时有豆瓣 DW1 则把 DW1 放在最后。两种回执分别验签，不能互换。回执包含书目信息，不加密，请勿公开。

Mac 只从原配对会话的助手回复接收，使用已有接力轮询，不启动飞书机器人。仅在已有季度追踪程序的私有状态文件 `~/.local/share/douban-weread/release-watch/state.json` 中显式绑定会话、公钥及启用时间后生效。按微信读书书目 ID 和 ISBN 去重，保留已完成、已提交待回读的进度和下次检查日期。接收动作只登记书目，正式上架和书架写入由独立的季度检查程序核验。

## 可选的 Mac 接力

只在已配对的私有豆包工作会话使用。每台云电脑各自生成签名密钥，Mac 只保留公钥并绑定一个会话。云端私有启动器设置 `DOUBAN_EGO_HANDOFF=1`。只有用户授权同步时的豆瓣 403 或 503（包括本批因此跳过的书）生成一条批量回执。只读、418、429、微信读书错误、版本待选均不生成。微信读书仍只在原环境执行。

写入前遇到 403 或 503，本机重新核对账号、版本、ISBN 和已有状态。Ego Lite 在整页定位收藏按钮，只有当前书的收藏区完整显示唯一一组“想读、在读、读过”且没有已有状态或版本冲突时，才可补标。提交时或写后回读遇到上述错误，本机只查状态，即使显示未收藏也不再提交。

在云端项目目录中用原有私有环境运行以下命令配对。选择自己已标记的版本做只读验收。不要转发私钥，输出只有公钥和签名的只读任务。签名串有防篡改能力，不提供加密，含有书目和账号校验信息，请勿发布。云端要将本仓库技能中转发 DW1 的规则加入原技能。

```bash
.venv/bin/python -m douban_weread.ego_handoff --pair --subject SUBJECT_ID --isbn ISBN
```

Mac 需要 Node 20+、已登录同一账号的 Ego Lite、已授权的豆包 CLI 和完整的豆瓣历史索引。在本地 `~/.local/share/douban-weread/ego/pair.json` 保存 `session`（原会话 ID 字符串）和 `public`（去掉 DWPK1. 的公钥），目录权限 700，文件权限 600。只绑定自己控制的云电脑。日常用当前工作树和项目虚拟环境运行。

```bash
python -B -m douban_weread.ego_local
python -B -m douban_weread.ego_local --status
python -B -m douban_weread.ego_local --resume
```

首条命令可由 macOS LaunchAgent 每三分钟单次执行。只读导出指定会话到内存，只检查助手回复中的签名串，不发提示词，不保存聊天。签名串 24 小时内有效，Mac 需要在线且用户已登录。缺少签名、任务串未转发、过期、账号不符、无法确认版本或状态时不会新增想读。查询记录保存在上述私有目录，状态含新增并回读成功 added_verified、保留 wish/reading/read、人工复核 review 和未核实 unverified。遇到人机验证时交还 Ego Lite，完成后运行第三条命令。不要自动处理验证码。已尝试保存后中断的任务仅回读。

在 Mac 停用独立定时任务可执行 `launchctl bootout gui/$(id -u)/com.lcubed.douban-weread.ego-handoff`，并移走同名 LaunchAgent plist 以免下次登录加载。云端移除上述开关即可停止生成任务。不要启动飞书机器人。
