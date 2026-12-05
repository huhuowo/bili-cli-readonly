# bili-cli (Read-Only Edition / 只读防鱼灾版)

> Forked from [kukemc/bili-cli](https://github.com/kukemc/bili-cli) under the [MIT License](LICENSE).
> 完整保留上游原作者版权与 MIT 许可声明；本分支仅做**最小权限只读裁剪**，物理切除全部社交与投稿写操作。

## 为什么做「只读防鱼灾版」？

给 AI Agent 接入 B 站工具时，如果把**发评论、点赞、投币、发动态、发私信、投稿**等写权限一并暴露给大模型：
1. **防「鱼灾」**：避免自动化 Agent 在评论区批量刷评、制造低质量 AI 评论污染社区生态；
2. **保护个人账号**：规避脚本化高频写操作触发 B 站风控、评论阴影折叠或封号风险；
3. **落地 OWASP `MCP02`（最小权限隔离）**：不依赖“提示词里口头提醒 AI 别乱发评论”，而是直接从 **CLI 命令树**与 **MCP Server 源码层**物理移除写接口，即使遭遇间接提示词注入（Indirect Prompt Injection），Agent 也不存在可调用的写工具。

---

## 改动对照（上游 vs 本只读版）

### ✅ 完整保留的只读能力（全 JSON 输出）
- **账号鉴权**：`bili auth login / status / logout`（本地扫码登录与状态查询）
- **看视频与信息提取**：`bili video info / stats / subtitle / danmaku / frames / relation / watch / transcribe / chapters / summary`
- **发现与检索**：`bili search video / user`、`bili hot search / popular / weekly / precious / rank`、`bili feed recommend / timeline / notifications / replies / mentions / likes / system / inbox`
- **只读查看社区内容**：`bili comment list / replies / check / emotes / images`、`bili dynamic list / show / vote`、`bili article show / drafts / articles / categories`
- **用户与数据分析**：`bili user info / videos / coins / favs / bangumi / likes / games / collections / articles / blocked / following / followers`、`bili me show / favs / fav-videos / stats`、`bili data overview / trend / audience / fans / active_hours / videos / video / diagnose`
- **MCP 只读服务 & 机器可读 Schema**：`bili schema`、`bili mcp serve`（仅暴露只读工具 + 本地扫码登录）

### ❌ 已从源码物理切除的全部写操作
- **整组移除**：`upload`（投稿/编辑稿件）、`danmaku`（发弹幕/互动弹幕）、`season`（建删合集）、`autoreply`（自动回复写规则）
- **精准切除**：
  - `comment`：`post` / `reply` / `pin` / `like` / `delete`
  - `video`：`like` / `coin` / `fav` / `triple`
  - `dynamic`：`post` / `delete`
  - `dm`：`send`
  - `user`：`follow` / `unfollow` / `block` / `unblock`
  - `me`：`fav-create` / `fav-copy` / `fav-move` / `fav-sort` / `fav-sort-videos` / `set-sign` / `set-name` / `set-avatar`
  - `article`：`image` / `draft` / `publish` / `update` / `delete` / `watch` / `embed`
- **MCP Server 切除**：`post_comment` / `reply_comment` / `send_dm` / `post_dynamic`

---

## 安装与验证

```bash
git clone https://github.com/huhuowo/bili-cli-readonly.git
cd bili-cli-readonly
pip install -e .
```

验证当前命令树与只读安全门禁：

```bash
# 查看全部已注册只读命令（JSON）
bili schema

# 运行只读安全回归测试（确认 0 个写命令、0 个 MCP 写工具）
pytest tests/test_readonly_guard.py
```

---

## 致谢与协议

- 上游项目：[kukemc/bili-cli](https://github.com/kukemc/bili-cli)
- 开源协议：[MIT License](LICENSE)
