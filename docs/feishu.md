# 用手机飞书继续 Mac 上的会话

在 NooMesh 菜单栏点 **飞书**，绑定一个飞书机器人私聊。配对后直接发文字，Mac 上的 Codex 会在同一个私聊里回复。无需先选择会话。NooMesh 使用飞书官方 SDK 的长连接，Mac 无需公网地址。这个流程采用 [OpenClaw 的手动接入方式](https://docs.openclaw.ai/channels/feishu/setup)。

## 首次连接

1. 在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用，添加**机器人**能力。建议为这台 Mac 单独创建机器人，将可用范围限制到自己。
2. 在「权限管理」申请两项应用身份权限，分别为[读取用户发给机器人的单聊消息](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive?lang=zh-CN)（`im:message.p2p_msg:readonly`）和[以应用身份发消息](https://open.feishu.cn/document/server-docs/im-v1/message/create?lang=zh-CN)（`im:message:send_as_bot`）。
3. 从「凭证与基础信息」复制 App ID 和 App Secret，粘贴到 **NooMesh → 飞书**，点击**保存并连接**。密钥只填在 Mac 的设置里。若提示缺少 SDK，可复制面板中的安装命令。
4. 保持 Mac 上的连接运行。在飞书开放平台「事件与回调」选择**使用长连接接收事件**，添加「接收消息」事件 `im.message.receive_v1`，创建版本并发布。企业审批通过后，用自己的账号找到机器人。
5. 在 Mac 上点**生成配对码**，用手机私聊机器人，直接发送 8 位数字或面板上的完整 `/pair` 指令。配对码 10 分钟内有效，输错 5 次需重新生成。请勿把配对码发到群里。配对后单独发送 8 位数字会显示配对状态。需要把数字发给代理时，请加上说明文字。

## 从手机发送消息

第一条普通消息会在 Mac 上创建一个飞书专属 Codex 对话。后续消息沿用它，重启 NooMesh 或暂停后恢复连接也会保留上下文。专属对话使用独立的空工作目录。要接着做已有项目，请切换到对应的 Codex 或 VS Code Copilot 会话。

| 在机器人私聊发送 | 结果 |
| --- | --- |
| 你好，帮我写一个简单的例子 | 默认发给 Mac 上的 Codex |
| 把刚才的例子改成 Python | 沿用上文继续对话 |
| `/sessions` | 查看可切换的项目会话、标题及忙碌状态 |
| `/use 45e0c88c-a123` | 选中一个会话，请替换成列表里的实际编号 |
| 继续检查刚才的修改，告诉我测试结果 | 发送到已选会话，后续消息沿用这个选择 |
| `/codex` | 返回原来的飞书专属 Codex 对话 |
| `#792bd340-5a67 汇报进度` | 临时指定另一个会话，保留原选择 |
| `/status` 或 `/help` | 查看当前选择或用法 |

编号有歧义或会话已离线时，重新发送 `/sessions`。手动选中的项目离线时，机器人会提示你重新选择。专属对话直接返回答案，项目回复会带上会话编号。每条指令最多 4000 个字符。忙碌会话会等待空闲，排队超过 10 分钟的消息不会再执行。只接收配对账号在同一租户、同一私聊里发来的文字。群消息、机器人消息和附件都会忽略。

## 等待回复

消息进入队列后，机器人会显示处理提示，直到发回结果或超时说明。每条消息的处理提示彼此独立。

- 使用首次连接时的两项权限即可。机器人会发送一条带 ⏳ 的提示，随后[将这条提示改为回复](https://open.feishu.cn/document/server-docs/im-v1/message/update?lang=zh-CN)。如果飞书拒绝编辑，机器人会另发回复。
- 如果希望在原消息下看到 [Typing 表情](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce?lang=zh-CN)，可在飞书开放平台申请[发送、删除消息表情回复](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/create?lang=zh-CN)权限并重新发布。机器人会优先使用该表情，在回复完整发出后[移除表情](https://open.feishu.cn/document/server-docs/im-v1/message-reaction/delete?lang=zh-CN)。

## 离开前检查

- 保持 Mac 登录、联网且系统唤醒。锁屏可用。系统睡眠、关机或合盖进入睡眠时，长连接无法收发。菜单栏登录启动时会恢复已启用的服务。NooMesh 不修改电源设置。
- **VS Code Copilot** 需要加载新版 NooMesh 扩展。首次更新后用 ⌘Q 完全退出并重新打开 VS Code，保持目标 Copilot 会话打开。在该会话先发一条本地消息，再等几秒查看列表。只有最近 45 秒内上报过新版扩展心跳的会话可以接收消息。操作沿用 Copilot 的权限，遇到本地确认可能需要回到电脑处理。
- **Codex** 需要 Mac 上的 Codex 能正常调用模型。专属对话无需已有会话记录。项目列表包含最近 7 天的 Codex 记录和在线的 VS Code 会话，合计最多显示 32 个。NooMesh 用本地 Codex App Server 按完整 ID 恢复已保存的会话，核对工作目录和权限。原会话只读时继续只读，其他受支持的会话最多可在工作目录写入。远程操作不会自动批准权限请求。单轮等待上限 20 分钟，超时后请先核对电脑端进度。
- 先发一条「只回复收到」验证目标和回信。若无回复，检查菜单栏连接状态、应用是否已发布、事件和两项权限是否生效，以及是否有其他客户端共用该机器人。

## 隐私与停用

配对账号能查看会话标题，并向所选代理发出操作指令。飞书会处理发送的指令和收到的回复。请确认项目允许把这些信息发到飞书。NooMesh 会遮盖部分敏感内容，无法识别所有私密信息。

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
