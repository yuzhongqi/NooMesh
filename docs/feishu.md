# 用手机飞书继续 Mac 上的会话

在 NooMesh 菜单栏点 **飞书**，绑定一个飞书机器人私聊。配对后直接发文字，Mac 上的 Codex 会在同一个私聊里回复。无需先选择会话。NooMesh 使用飞书官方 SDK 的长连接，Mac 无需公网地址。这个流程采用 [OpenClaw 的手动接入方式](https://docs.openclaw.ai/channels/feishu/setup)。

## 首次连接

1. 在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用，添加**机器人**能力。建议为这台 Mac 单独创建机器人，将可用范围限制到自己。
2. 在「权限管理」申请两项应用身份权限，分别为[读取用户发给机器人的单聊消息](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive?lang=zh-CN)（`im:message.p2p_msg:readonly`）和[以应用身份发消息](https://open.feishu.cn/document/server-docs/im-v1/message/create?lang=zh-CN)（`im:message:send_as_bot`）。
3. 从「凭证与基础信息」复制 App ID 和 App Secret，粘贴到 **NooMesh → 飞书**，点击**保存并连接**。密钥只填在 Mac 的设置里。若提示缺少 SDK，可复制面板中的安装命令。
4. 保持 NooMesh 与飞书的连接，在飞书开发者后台打开「事件与回调 → 事件配置」，选择**使用长连接接收事件**，添加「接收消息」事件 `im.message.receive_v1`。
5. 在「事件与回调 → 回调配置」选择**使用长连接接收回调**，添加「卡片回传交互」`card.action.trigger`，创建版本并发布。**已有机器人**也需补上此回调并重新发布，无需新增权限。
6. 企业审批通过后，在 Mac 上点**生成配对码**。在手机上用自己的飞书账号私聊机器人，直接发送 8 位数字或面板上的完整 `/pair` 指令。配对码 10 分钟内有效，输错 5 次需重新生成。请勿把配对码发到群里。配对后单独发送 8 位数字会显示配对状态。需要把数字发给代理时，请加上说明文字。

## 新建会话

在已配对的飞书私聊里，第一条普通消息默认会在 Mac 上创建一个飞书专属 Codex 会话。后续消息沿用当前会话，重启 NooMesh 或暂停后恢复连接也会保留上下文。

**使用空目录**时，直接发第一条消息即可。想换个话题，发送 `/new` 或点 `/sessions` 卡片上的**新建 Codex 会话**，再发第一条消息。也可以直接发送 `/new <第一条消息>`。以上方式默认各用一个独立的空工作目录。

**使用已有项目**时，发送 `/projects`，或在 `/sessions` 卡片上点**选择项目新建**。列表只显示已在 NooMesh 注册并在这台 Mac 上授权的工作区。找到目标工作区，点**新建读写会话**，再发第一条消息，Codex 就会在该目录开启新会话。若找不到项目，请在 Mac 的 NooMesh 菜单栏检查工作区和本机授权。

新建会话时，Codex 会申请工作目录内的读写权限（`workspace-write`），实际权限受本机和组织策略限制。新会话不继承旧对话的上下文，也不会更改旧会话的权限。

## 继续旧会话

想继续旧会话，发送 `/sessions`，点卡片上的**会话 ID** 即可切换，效果与发送 `/use <id>` 相同。卡片默认显示 Mac 上 Codex 的「最近」列表，标题和顺序与 Mac 一致。卡片上可以翻页或返回最新的飞书专属会话。有 Copilot 会话在线时，点 **VS Code** 查看。

NooMesh 通过本机 Codex 的 `thread/list` 读取最近 50 个未归档的主会话，每页 6 个，不含子代理会话。飞书专属对话若在其中，会显示原来的标题。工作目录不可用的会话仍会列出，但无法选中。

切回 Mac 上的旧会话时，NooMesh 保留原有的沙箱权限上限，只读会话仍然只读。若要在同一项目中修改文件，可用 `/projects` 新建读写会话。发送 `/status` 查看当前会话，发送 `/codex` 返回最新的飞书专属 Codex 会话。

## 等待回复

消息进入队列后，机器人会显示处理提示，直到发回结果或超时说明。每条消息都有自己的提示，切换会话不会把旧回复发到新提示上。

- 使用首次连接时的两项权限即可。机器人会发送一条带 ⏳ 的提示，随后[将这条提示改为回复](https://open.feishu.cn/document/server-docs/im-v1/message/update?lang=zh-CN)。如果飞书拒绝编辑，机器人会另发回复。
- 如果希望在原消息下看到 [Typing 表情](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce?lang=zh-CN)，可在飞书开放平台申请[发送、删除消息表情回复](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/create?lang=zh-CN)权限并重新发布。机器人会优先使用该表情，在回复完整发出后[移除表情](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/delete?lang=zh-CN)。

处理提示只表示消息已收到。使用手机审批时，仍需在审批卡片上单独确认。

## Codex 操作审批

新配对默认使用手机审批。可在 Mac 的 **NooMesh → 飞书 → 操作审批** 中打开或关闭 **Codex 自动审核**，无需重新配对。

- **开启自动审核**后，Codex 会自动审核受支持的额外权限请求，包括在沙箱外运行命令的请求。未获批或无法自动审核的操作会被拒绝。机器人不会发送审批卡片，选择项目和切换会话的卡片仍可使用。
- **关闭自动审核**后，机器人会在配对私聊里发送审批卡片。请核对会话、工作目录、请求原因和完整命令或文件改动，再点**仅允许本次**或**拒绝**。批准只对本次操作有效。请求无效、无法安全完整地展示、卡片送达失败或 3 分钟内未确认时，系统会拒绝该操作。

两种模式都受本机和组织策略限制。获批的命令可能在沙箱外运行、访问网络或读写工作目录以外的文件。

Codex 开始处理下一条飞书消息时使用新设置。新会话、旧会话和用 `#会话编号` 临时指定的会话都适用。已经发出的审批请求不会自动获批，切换时可能会被拒绝。

切换不会更改 Codex 全局设置或 VS Code 的权限与确认提示。在 Mac 上打开同一个 Codex 会话时，可能沿用该会话上次使用的审批模式。

也可在 Mac 终端运行 `llr feishu-config --auto-review --approve` 开启自动审核，或运行 `llr feishu-config --manual-review --approve` 恢复手机审批。运行 `llr feishu-status` 可查看 `approval_mode` 的当前值，分别为 `auto_review` 和 `manual`。

## 常用指令

| 在机器人私聊发送 | 结果 |
| --- | --- |
| 你好，帮我写一个简单的例子 | 默认发给 Mac 上的 Codex |
| 把刚才的例子改成 Python | 沿用上文继续对话 |
| `/new` | 下一条普通消息会开启新的飞书专属会话 |
| `/new 帮我列一份出行清单` | 开启新会话并发送「帮我列一份出行清单」 |
| `/projects` | 选择已授权的工作区，点**新建读写会话**后发送第一条消息 |
| `/sessions` | 查看 Codex「最近」列表，点会话 ID 切换 |
| `/use 45e0c88c-a123` | 手动切换，请替换成卡片上的实际 ID |
| 继续检查刚才的修改，告诉我测试结果 | 发送到已选会话，后续消息沿用这个选择 |
| `/codex` | 返回最新的飞书专属 Codex 会话 |
| `#792bd340-5a67 汇报进度` | 临时指定另一个会话，保留原选择 |
| `/status` 或 `/help` | 查看当前选择或用法 |

编号有歧义或会话已离线时，重新发送 `/sessions`。选中的项目离线时，机器人会提示你重新选择。专属对话直接返回答案，项目回复会带上会话编号。每条指令最多 4000 个字符。忙碌会话会等待空闲，排队超过 10 分钟的消息不会再执行。只处理配对账号在同一租户、同一私聊里的文字和卡片操作。群消息、机器人消息和附件都会忽略。

## 离开前检查

- 保持 Mac 登录、联网且系统唤醒。锁屏可用。系统睡眠、关机或合盖进入睡眠时，长连接无法收发。菜单栏登录启动时会恢复已启用的服务。NooMesh 不修改电源设置。
- **VS Code Copilot** 需要加载新版 NooMesh 扩展。首次更新后用 ⌘Q 完全退出并重新打开 VS Code，保持目标 Copilot 会话打开。在该会话先发一条本地消息，再等几秒查看列表。只有最近 45 秒内上报过新版扩展心跳的会话可以接收消息。操作沿用 Copilot 的权限，遇到本地确认可能需要回到电脑处理。
- **Codex** 需要 Mac 上的 Codex 能正常调用模型。专属对话无需已有会话记录。NooMesh 用本地 Codex App Server 按完整 ID 恢复已保存的会话，核对工作目录和权限。单轮等待上限 20 分钟，超时后请先核对电脑端进度。
- 先发一条「只回复收到」验证目标和回信。若无回复，检查菜单栏连接状态、应用是否已发布、事件和两项权限是否生效，以及是否有其他客户端共用该机器人。

## 隐私与停用

配对账号能查看会话标题和已授权的工作区，向所选代理发出指令，并在手机审批模式下审批操作。飞书会处理指令、回复和卡片内容，包括工作目录、命令和文件改动。请确认项目允许把这些信息发到飞书。NooMesh 会遮盖部分敏感内容，无法识别所有私密信息。

Mac 默认把应用凭据和配对信息保存在当前用户可读写的 `~/.local-learning-runtime/feishu.json`（权限 `0600`）中。待执行的指令和待发送的回复暂存于本机 SQLite，指令被领取后清空正文，回复发送成功后删除队列记录。会话本身仍保留在对应客户端。

在菜单栏选择**暂停**可断开连接并清空队列。**解除配对**会移除账号和专属对话的关联，重新配对会启用新的对话。更换应用或密钥也需要重新配对。已交给代理执行的操作可能仍会完成。

## 从源码安装或更新

普通 NooMesh 安装仍可仅使用 Python 标准库。飞书需要可选依赖。已有安装可在仓库目录运行下列命令，使用安装 NooMesh 的同一个虚拟环境。

```bash
LLR="$HOME/.local/share/noomesh/venv/bin/llr"
"$HOME/.local/share/noomesh/venv/bin/python" -m pip install -e '.[feishu]'
"$LLR" host-stop
"$LLR" setup --client vscode-copilot --approve
"$LLR" menubar-stop --keep-autostart
"$LLR" menubar-start --install-login-agent --approve
"$LLR" feishu-status
```

如果本机未接入所需客户端，请按 [NooMesh 安装说明](../README.md#one-click-agent-install-prompt)设置。已有 VS Code 安装更新源码后需要重新运行 Copilot 设置命令以同步扩展。仅更新 SDK 不会替换已安装的扩展。
