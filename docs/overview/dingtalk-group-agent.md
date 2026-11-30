# 钉钉群助手：接单、处理、同群反馈

一个独立进程轮询当前 `dws` 账号的结构化 `@我`，只接一个白名单群。群机器人以自己的身份发两条消息：接单、处理结果，两条都带相同任务号和「由 AI 发送」标记。现有 `dwsd` 仍不调用模型，ClaudeCenter 的发布确认也不变。

## 启用

前置条件：`dws` 登录被 `@` 的账号；目标是经授权的内部测试群；群中已有可通过 `dws chat message send-by-bot` 发消息的应用机器人，运行环境已配置相应权限。macOS 上沿用 Twin 的本地 Keychain。配置 Anthropic API 访问（如用 `ant auth login` 或从密钥管理器设置 `ANTHROPIC_API_KEY`）。

1. 运行 `dws contact user get-self --format json` 取唯一 `orgEmployeeModel.userId`，不要填显示名或 `openDingTalkId`。用 `dws chat search --query "测试群名" --format json` 核对目标 `openConversationId`，从机器人配置获取其 Code。不要把凭据、群 ID 或真实消息放进版本控制。
2. 获得群数据处理许可并通知群成员：明确提交的任务文本会在脱敏后发给 Claude（Opus 5.5，启用服务端模型回退），处理结果会发回群；不要发送秘密或未经授权的资料。群内其他聊天、私聊、引用历史和附件不会作为模型上下文。没有任务前缀则只提示用法。
3. 安装并启动，`GROUP_ID`、`DWS_USER_ID`、`ROBOT_CODE` 用上一步查到的实际值：

```bash
python3 -m pip install -e '.[group-agent]'
```

```bash
dws-agent init
```

```bash
dws-agent group-agent run --group "$GROUP_ID" --user-id "$DWS_USER_ID" --robot-code "$ROBOT_CODE" \
  --enable-group-replies --share-text-with-claude
```

启动后在目标群用钉钉的真实 `@` 选择该账号，发送 `@群助手账号 总结：今天交付导出修复，权限问题明天复查。`。也支持 `翻译：`、`整理：`、`起草：`、`问答：`。纯文本 `@姓名` 不用作触发依据。首次启动不主动回放历史；后续重启从已持久化的检查点继续。每个 `DWS_AGENT_HOME` 只允许一个运行实例。

当前账号版本如果没有引用回复命令，群机器人仍通过实际可用的 `send-by-bot` 发帖。消息用任务号关联原请求，不是钉钉引用气泡。这个入口只处理提交的文本和一般知识；没有 Shell、本地库、工作区、网页读取或发布工具。需要修改仓库、访问私有系统或部署的任务，仍由原人工确认的流程承接。

## 验证与排查

```bash
dws-agent group-agent status
```

- **接单与去重**：将群、组织和源消息 ID 派生为稳定任务键，处理成功的分页与游标一并落库。重叠窗口内的重复返回不新建任务。请求和结果以 AES-GCM 存储，状态和审计不打印正文。
- **处理与反馈分开**：`work` 是文本任务结果；`ack`、`feedback` 是两次发帖的状态。`accepted` 代表收到机器人的发送受理凭据，不代表成员已看见。超时、缺回执、发送中断等记 `unknown`，不自动重发，以免重复消息。完成但尚未发起反馈的任务重启后补发；中断的模型处理报告失败，不自动重复计费。
- **发送授权**：两个开关缺一不可。群回复需通过现有 `PolicyGate`、绑定具体命令的一次性确认、`Executor`、`dws-shim`，日志按任务关联。全局 kill switch 生效时不再接取或执行新的任务动作。
- **实群验收**：管理员在该测试群触发上面的示例，核对同群同任务号的两条消息和文本结果；对照 `status` 检查受理状态。再在同群发不带 `@` 的同样文本，确认不产生任务。不以退出码或本地模拟代替实群验证。

```bash
python3 -m pytest -q tests/test_group_agent.py
```
