# 字段与规则配置版本

> 对应服务版本 0.3.0

字段和分析规则分别管理自己的版本、版本名称和长期默认。先在配置页确定默认版本，后续上传和重试即可直接使用。字段配置与规则配置的默认选择互不影响。

## 设置长期默认

在字段或规则的版本管理中选择默认：

| 选择 | 后续任务使用的配置 | 保存新版本后 |
|---|---|---|
| 最新 | 每次提交时的最新版本 | 自动跟随新版本 |
| 固定版本，如 V2 | 始终使用 V2 | 继续使用 V2 |

接口中 `default_version=null` 表示动态跟随最新；整数表示固定版本。例如，最新为 V3 时把默认设为 V2，之后保存 V4，默认仍为 V2。需要恢复跟随最新时，将默认改回 `null`。

上传、重试弹窗不再逐次选择配置版本。API 请求未传 `field_versions` / `rule_versions` 时，采用各字段、规则的长期默认；显式传入版本映射时，映射中的配置以请求指定的版本为准，其余配置仍使用长期默认。上传的映射使用 multipart 表单中的 JSON 字符串，重试的映射使用 JSON 请求体。

```json
{
  "field_versions": {"total_assets": 2},
  "rule_versions": {"assets_positive": 3}
}
```

任务保存的 `config_snapshot` 包含实际选用的版本及配置内容。后续调整默认、修改配置或删除其他历史版本，都不会改写已经保存的任务快照。

字段和规则的“启用”是全局开关，对默认版本和 API 显式指定的历史版本统一生效。关闭后，后续任务不会执行该配置；重新开启后仍采用原先设置的默认版本。历史只读预览保留当时保存的 `enabled` 值，实际提交任务时采用当前全局启用状态。

## 查看、命名和删除

版本可以使用名称标签，例如“年报正式版”或“提示词试验版”。名称便于识别，API 指定版本仍使用整数版本号。保存字段或规则时可通过 `version_name` 设置名称，也可以单独修改已有版本的名称。

在版本管理中打开预览，会进入独立的只读视图；查看历史配置不会改变长期默认。历史列表返回各版本的 `name`、`config`、`created_at` 和 `updated_at`。

最新版本和当前固定默认版本不能删除。其他历史版本可在前端完成强确认后删除；需要删除固定默认的旧版本时，先将默认切换到其他版本或“最新”。

## API 速查

以下接口均需有效凭证，见 [登录与接口访问控制](../api/auth.md)。响应沿用通用 `ResponseWrapper`。

| 操作 | 字段接口 | 规则接口 |
|---|---|---|
| 历史列表 | `GET /extraction/fields/{field_id}/versions` | `GET /analysis/rules/{rule_id}/versions` |
| 查看单版配置 | `GET /extraction/fields/{field_id}/versions/{version}` | `GET /analysis/rules/{rule_id}/versions/{version}` |
| 设置长期默认 | `PUT /extraction/fields/{field_id}/default-version` | `PUT /analysis/rules/{rule_id}/default-version` |
| 修改版本名称 | `PATCH /extraction/fields/{field_id}/versions/{version}/name` | `PATCH /analysis/rules/{rule_id}/versions/{version}/name` |
| 删除历史版本 | `DELETE /extraction/fields/{field_id}/versions/{version}` | `DELETE /analysis/rules/{rule_id}/versions/{version}` |

设置固定默认的请求体：

```json
{"version": 2}
```

恢复动态跟随最新的请求体：

```json
{"version": null}
```

修改版本名称的请求体：

```json
{"name": "年报正式版"}
```

新增或更新配置仍使用 `POST /extraction/fields`、`POST /analysis/rules`，在原配置请求中增加可选的 `version_name`。完整配置字段见 [字段接口参考](../api/extraction.md) 与 [规则接口参考](../api/analysis.md)。

名称字段在不同接口中的位置如下。`version_name` 是保存配置时的请求字段；版本名称是独立元数据，不放入历史快照的 `config` 对象。

| 场景 | 字段 / 位置 | 示例 |
|---|---|---|
| 创建字段或规则版本 | `POST` 请求体：`version_name` | `"version_name":"年报正式版"` |
| 字段 / 规则配置列表 | `GET /extraction/fields`、`GET /analysis/rules`：`version_names` | `{"1":"初始版","2":"年报正式版"}`；键是字符串版本号 |
| 历史版本列表 | `versions[]`：`name` | `{"version":2,"name":"年报正式版"}` |
| 查询单个版本 | `data.name` | `{"version":2,"name":"年报正式版"}` |
| 单独修改名称 | `PATCH .../versions/{version}/name` 请求体：`name` | `{"name":"年报正式版"}` |

例如，新增下一版字段配置时，在原有完整配置中加入名称：

```json
{
  "field_id": "company_name",
  "type_id": "financial_report",
  "field_name": "公司名称",
  "source_type": "text",
  "version_name": "年报正式版",
  "search_type": "context",
  "search_config": {"keywords": ["公司名称"]},
  "text_extract_prompt": "提取公司名称：<search_result>公司名称</search_result>"
}
```

规则配置同样在 `POST /analysis/rules` 请求体中传 `version_name`。名称首尾空白会被去除，最长 200 字符；若在 POST 中修改已有版本而省略 `version_name`，原名称保留。
