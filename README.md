# Open Agent Plugins

AI4C-504 实验室公开维护的 Codex 插件市场。任何人都可以从这里安装插件。个人项目、授权信息和工作日报由使用者自行管理。

| 插件 | 版本 | 用途 |
| --- | --- | --- |
| [AI4C 工作区日报](plugins/ai4c-daily/README.md) | 0.3.0 | 选择本地工作区和接收日报的 GitHub 仓库，生成每日摘要，支持定时提交和漏报补交。 |

## 安装市场与日报插件

在 macOS 的终端或 Windows 的 PowerShell 中运行以下两条命令。首次使用需要 Git、已登录且支持 `codex plugin` 的 Codex CLI 和支持本地项目的桌面端。日报插件还需要 Python 3.9 或以上版本。

```sh
codex plugin marketplace add https://github.com/AI4C-504/Open-Agent-Plugins.git --ref main --sparse .agents/plugins --sparse plugins
codex plugin add ai4c-daily@ai4c-open
```

完全退出并重启桌面端，审阅插件的 Hooks。也可以只运行第一条命令，重启后在插件目录选择 **AI4C-504 Open Agent Plugins** 安装。

## 使用工作区日报

在 Codex 中连接有权写入自己目标仓库的 GitHub 账号，打开要总结的本地项目，选择「AI4C 工作区日报」并发送下面的请求。

> 请用 AI4C 工作区日报绑定当前项目。问我姓名和接收日报的 GitHub 仓库，检查权限和谁能看到日报，先预览。

本人确认后，插件可在指定仓库的默认分支创建 `daily-reports/姓名/YYYY-MM-DD.md`。**建议选择私有仓库**。公开仓库中的署名和摘要可以被所有人看到。插件没有预设收件仓库，安装不会自动收集对话或提交内容。

[查看完整设置、补报、换仓和停用说明](plugins/ai4c-daily/README.md)

## 更新

```sh
codex plugin marketplace upgrade ai4c-open
```

重启桌面端后，重新审阅有变更的 Hooks。可用 `codex plugin list -m ai4c-open --json` 检查版本。

## 目录

- [市场清单](.agents/plugins/marketplace.json) 声明可安装的插件。
- [plugins](plugins/) 每个子目录包含一个插件。
- [tests](tests/) 包含使用临时目录和模拟数据的离线测试。在仓库根目录用 `python3 -IB -m unittest discover -s tests -v` 运行，Windows 将 `python3` 换为 `py -3`。

[Codex 插件开发与分发文档](https://developers.openai.com/plugins/build/plugins)
