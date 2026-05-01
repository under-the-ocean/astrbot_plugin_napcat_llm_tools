# astrbot_plugin_napcat_llm_tools

为 AstrBot LLM 提供 NapCat / OneBot 调用能力。

本版本采用 **单工具统一入口** 设计：只向 LLM 注册一个工具 `napcat_call`，避免注册大量工具导致模型上下文膨胀、工具列表卡顿或签名残留问题。

## 工具

### napcat_call

统一调用 NapCat / OneBot action。

参数：

- `action: string`：OneBot / NapCat action 名称，例如 `get_login_info`、`get_group_list`、`ocr_image`、`set_group_ban`。
- `params_json: string`：JSON 对象字符串，作为 action 参数；无参数时填 `{}`。

示例：

```json
{
  "action": "get_login_info",
  "params_json": "{}"
}
```

```json
{
  "action": "get_group_member_info",
  "params_json": "{\"group_id\":1067208919,\"user_id\":1930347655,\"no_cache\":false}"
}
```

```json
{
  "action": "set_group_ban",
  "params_json": "{\"group_id\":1067208919,\"user_id\":1930347655,\"duration\":60}"
}
```

## OCR

调用 `ocr_image` 时，插件会对 `image` 参数做兼容处理：

- 本地文件路径：自动读取并转换为 `base64://...`
- 裸 base64：自动补 `base64://`
- 已经是 `base64://`：原样传入
- `http://` / `https://` URL：原样传入
- 其他 file_id：原样传入

示例：

```json
{
  "action": "ocr_image",
  "params_json": "{\"image\":\"/path/to/image.png\"}"
}
```

## 权限管理

虽然只暴露一个工具，但内部仍按 action 做权限控制：

- `enable_readonly_tools`：控制只读接口
- `enable_low_risk_tools`：控制低风险接口
- `enable_dangerous_tools`：控制高风险接口
- `enable_send_message_tools`：额外控制主动发消息接口，默认关闭
- `allowed_user_ids`：高风险工具额外白名单
- `allowed_group_ids`：允许操作的群号范围；为空表示不限制
- `max_ban_duration`：限制最大禁言秒数
- `history_max_count`：限制历史消息读取数量

管理员判断优先使用 AstrBot 的 `event.is_admin()`，并带有读取 `/AstrBot/data/cmd_config.json` 中 `admins_id` 的兜底逻辑。

## 安装

将本仓库放入 AstrBot 插件目录：

```bash
/AstrBot/data/plugins/astrbot_plugin_napcat_llm_tools
```

然后重启 AstrBot。

建议完整重启，而不是只重载插件，以避免旧工具注册表残留。
