# Open Agent Plugins

AI4C-504 实验室维护的公开 Codex 插件市场，收录面向科研、团队协作和日常工作的实用工具。

[浏览插件](#插件目录) · [添加市场](#添加市场) · [更新插件](#更新插件) · [贡献新插件](#贡献新插件)

## 添加市场

首次使用时，请先安装 Git 和支持 `codex plugin` 命令的 Codex CLI。在 macOS 终端或 Windows PowerShell 中运行以下命令。

```sh
codex plugin marketplace add https://github.com/AI4C-504/Open-Agent-Plugins.git --ref main --sparse .agents/plugins --sparse plugins
```

每台电脑只需添加一次市场。重启 Codex 桌面端，在插件目录中选择 **AI4C-504 Open Agent Plugins**，即可浏览并按需安装插件。

## 插件目录

点击插件名称查看使用说明、运行环境和所需权限。也可以在终端中直接运行对应的安装命令。

| 插件 | 用途 | 安装命令 |
| --- | --- | --- |
| [AI4C 工作区日报](plugins/ai4c-daily/README.md) | 汇总工作区活动，定时将个人日报提交到指定的 GitHub 仓库。 | `codex plugin add ai4c-daily@ai4c-open` |

## 更新插件

运行以下命令刷新市场、发现新插件并更新已安装的插件。

```sh
codex plugin marketplace upgrade ai4c-open
```

重启桌面端后，按提示审阅发生变化的权限和 Hooks。要查看市场中的全部插件、版本和安装状态，可以运行以下命令。

```sh
codex plugin list -m ai4c-open --available --json
```

## 贡献新插件

1. 在 [plugins/](plugins/) 下为插件创建独立目录。用 `plugin.json` 声明插件名称和版本，在插件自己的 `README.md` 中说明用途、依赖、权限和使用方法。
2. 在 [市场清单](.agents/plugins/marketplace.json) 的 `plugins` 数组中注册插件，并在本页的[插件目录](#插件目录)中添加一行。
3. 在 [tests/](tests/) 中补充测试，验证插件可以安装并正常运行，再提交 Pull Request。

现有离线测试可在仓库根目录运行。macOS 使用 `python3 -IB -m unittest discover -s tests -v`，Windows 使用 `py -3 -IB -m unittest discover -s tests -v`。

[Codex 插件开发与分发文档](https://developers.openai.com/plugins/build/plugins)
