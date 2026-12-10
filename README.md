# Douban-Weread

把书名、ISBN、截图里的书送到豆瓣「想读」和微信读书。明确版本可同步，多个版本先选择。

## 选择你的入口

| 入口 | 怎么用 | 状态 |
| --- | --- | --- |
| 飞书 Bot + RapidOCR | 在飞书直接发书名、ISBN 或图片。运行机器做本地识图，再匹配豆瓣版本、标记想读并查询微信读书。 | 已可用。使用本地 OCR 时无需语言模型。 |
| 豆包工作 · 云电脑 | 在豆包工作发截图，Douban-Weread 技能提取书名并一次提交整批。查到多个版本时请你选，其他明确的书继续处理。 | 已安装技能并验证云端批量查询。运行稳定性及 AI 额度节省仍在验收。 |
| 豆瓣 + 微信读书 · CLI | 用已配置的云端批量入口提交 JSON 书单。默认只读，明确要求才开启同步。 | 已验证豆瓣写后回读和微信读书书架写后回读。 |
| flomo 内容 → 微信读书查询 | 把 flomo 荐书文字或截图发给飞书 Bot，批量提取书名并返回微信读书匹配结果。 | V1.1 已实现，见 [PR #36](https://github.com/LCubed101/douban-weread/pull/36)，代码在 `agent/weread-shelf-baseline`。 |
| flomo MCP → 微信读书书架 | 直接从 flomo 按标签读取笔记，再查书并加入微信读书书架。 | 独立工作流待接线和端到端验收。 |

[豆包工作技能源码](skills/douban-weread/SKILL.md) · [云端批量入口与配置](docs/DOUBAO_BATCH.md)

### 同步规则

- 豆瓣已有「想读」「在读」或「读过」时保留状态。多个版本交给用户选择。
- 微信读书查询使用官方 Gateway 或已配置的 `weread-omni`。书架写入需要独立登录的 `weread-omni` 账号。
- 写入成功以写后回读为准。证据不足、查询出错、已提交但尚未核实分别显示。
- 豆包工作识图会使用豆包账户额度。Book Router 只做一次批量调用，耗时受上游查询影响。

每位用户配置自己的账号和凭证。配置留在实际运行环境。

## Requirements

- macOS / Linux
- Python 3.10+
- Git
- A Feishu app / bot if you want to use the chat interface
- Your own Douban Cookie for authenticated Want-to-Read actions
- WeRead catalog lookup via an official Agent Gateway API key or configured `weread-omni`
- A signed-in `weread-omni` account for bookshelf writes

## 飞书 Bot 快速开始

Clone the repository:

```bash
git clone https://github.com/LCubed101/douban-weread.git
cd douban-weread
```

Create a virtual environment and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -e .
```

RapidOCR is installed automatically through the project dependencies. OCR runs locally on your machine.

Create your local environment file:

```bash
cp .env.example .env
```

Fill in the values you actually use:

```env
FEISHU_APP_ID=
FEISHU_APP_SECRET=
DOUBAN_COOKIE=
WEREAD_API_KEY=
DATABASE_URL=sqlite:///data/douban-weread.db
```

For step-by-step instructions on safely obtaining and storing the Douban Cookie and WeRead API key, see [docs/AUTH_SETUP.md](docs/AUTH_SETUP.md).

Do **not** commit `.env` or paste real secrets into GitHub issues, screenshots or chat messages.

## Try the CLI first

Search by title:

```bash
douban-weread search "百年孤独"
```

Search by ISBN:

```bash
douban-weread search --isbn 9787544253994
```

The title search may return multiple editions so you can compare translator, publisher, publication date and ISBN.

## Run the Feishu bot

If this is your first time creating a Feishu bot, follow the step-by-step guide first: [docs/FEISHU_SETUP.md](docs/FEISHU_SETUP.md).

After configuring your own Feishu app credentials in `.env`:

```bash
douban-weread-feishu
```

The bot accepts book titles, ISBNs and images. Image OCR is performed locally with RapidOCR. When a cover is too ambiguous, the V1 behavior is conservative: it asks for a title, ISBN, Douban link, copyright page or barcode page instead of guessing an unrelated book.

## macOS: run automatically in the background

Install the LaunchAgent:

```bash
zsh scripts/install_launchagent.sh
```

It will start the bot immediately and launch it automatically when you log in to macOS.

Check whether it is running:

```bash
launchctl print gui/$(id -u)/com.lcubed.douban-weread.feishu | grep -E 'state =|pid =|runs =|last exit code'
```

A healthy result includes:

```text
state = running
pid = <PID>
```

Restart it manually if needed:

```bash
launchctl kickstart -k gui/$(id -u)/com.lcubed.douban-weread.feishu
```

Logs are written to:

```text
~/Library/Logs/douban-weread/bot.log
~/Library/Logs/douban-weread/bot.error.log
```

Uninstall the LaunchAgent:

```bash
zsh scripts/uninstall_launchagent.sh
```

## Douban authentication and Want-to-Read

Authenticated actions use a user-owned browser Cookie stored only in the local environment. The current implementation expects a complete `DOUBAN_COOKIE` containing at least `dbcl2` and `ck`.

Check authentication first:

```bash
douban-weread auth diagnose
douban-weread auth check
```

A state-changing CLI action requires explicit confirmation:

```bash
douban-weread wish --subject <DOUBAN_SUBJECT_ID> --confirm
```

Without `--confirm`, the command refuses to change state. After a write, the client reads the saved state back before reporting success.

See [docs/AUTH_SETUP.md](docs/AUTH_SETUP.md) for safe credential setup and [docs/DOUBAN_AUTH.md](docs/DOUBAN_AUTH.md) for the provider's authentication details.

## How matching works

A book title is not a unique identity. The same work can have different translators, publishers, publication dates, covers and ISBNs.

Edition matching prefers:

1. Exact ISBN match
2. Same title + author + translator
3. Same title + author + publisher
4. Same title + author + publication year
5. Same work, different edition available on WeRead

The project tries to preserve the edition you discovered while aligning the practical reading target to an edition that is actually readable on WeRead.

## WeRead states

- `AVAILABLE_EXACT`
- `AVAILABLE_ALTERNATIVE`
- `COMING_SOON`
- `NOT_FOUND`

## Privacy and cost

This project is intended to be self-hosted.

- Feishu App ID / Secret stay in your local `.env`.
- Douban Cookie and WeRead API key stay on your own machine.
- Local OCR uses RapidOCR / ONNX Runtime and does not send image OCR work to an LLM.
- The current V1 does not call OpenAI, Anthropic/Claude or Kimi APIs.
- Keeping the bot running uses some local memory and network connections, but does not consume LLM tokens.

## Troubleshooting

See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) for known failure modes and fixes.

Useful local checks:

```bash
ps aux | grep '[d]ouban-weread-feishu'
tail -50 ~/Library/Logs/douban-weread/bot.log
tail -50 ~/Library/Logs/douban-weread/bot.error.log
```

## Development

Run the full test suite:

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

## Roadmap

See [ROADMAP.md](ROADMAP.md).

## Acknowledgements

See [ACKNOWLEDGEMENTS.md](ACKNOWLEDGEMENTS.md).

## License

MIT
