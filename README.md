# Douban-Weread

把截图和书单里的书，送到豆瓣「想读」和微信读书。明确匹配的书可以同步，有多个版本时先选择。

## 选择使用方式

| 入口 | 怎么用 | 当前状态 |
| --- | --- | --- |
| 飞书 Bot + RapidOCR | 在飞书发书名、ISBN 或图片。运行 Bot 的机器负责 OCR、豆瓣版本匹配和微信读书查询。 | 已可用。 |
| 豆包工作 · 云电脑 | 发截图，Douban-Weread 技能识图后一次提交整批书。 | 技能已启用，批量流程已实测。豆瓣查询稳定性及 AI 额度节省仍在验收。 |
| 云端批量 CLI | 提交 JSON 书单，按需同步豆瓣想读和微信读书书架。 | 已验证实际写入和回读，代码在 Draft PR #81。 |
| flomo 内容 → 微信读书查询 | 把 flomo 荐书文字或截图发给飞书 Bot，批量提取书名并返回微信读书匹配结果。 | V1.1 已实现，见 [PR #36](https://github.com/LCubed101/douban-weread/pull/36)，代码在 `agent/weread-shelf-baseline`。 |
| flomo MCP → 微信读书书架 | 直接从 flomo 按标签读取笔记，再查书并加入微信读书书架。 | 独立工作流待接线和端到端验收。 |

云端版和豆包技能的源码、配置与实测记录见 [Draft PR #81](https://github.com/LCubed101/douban-weread/pull/81) 和 [云端批量使用说明](https://github.com/LCubed101/douban-weread/blob/codex/doubao-batch/docs/DOUBAO_BATCH.md)。

飞书 Bot 的本地 RapidOCR 路径无需语言模型。豆包工作识图使用豆包账户的 AI 额度。云端版的微信读书书架写入需要用户自己的 `weread-omni` 登录态。

本项目由用户自行部署。凭证留在实际运行环境。

## Requirements

- macOS / Linux
- Python 3.10+
- Git
- A Feishu app / bot if you want to use the chat interface
- Your own Douban Cookie for authenticated Want-to-Read actions
- Your own WeRead Agent API key for WeRead availability / shelf features

## Quick start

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
