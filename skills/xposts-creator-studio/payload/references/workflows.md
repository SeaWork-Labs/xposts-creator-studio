# 创作工坊工作流

## 连接、执行与交付

1. **整理意图。** 从用户消息和本轮已收到的素材提取用途、平台、对象和输出。仅需准备提示词、文案或分镜草稿时，可先在当前对话完成。
2. **检查连接。** 在 Skill 目录运行 `python scripts/xposts.py status`。连接正常就继续。若返回未连接，告诉用户可以在浏览器登录 xPosts 并授权，也可以把已有的 xPosts API Key 配到客户端的私密环境变量 `XPOSTS_API_KEY`。有 Key 的用户配置后再运行 status，禁止要求他们把 Key 发到聊天。使用 API Key 的用户可从[快捷充值](https://www.xposts.cn/quick-recharge.html)领取，或从[工作台开发者页面](https://www.xposts.cn/app/developer)使用已有账号管理密钥。
3. **完成浏览器授权。** 用户选择这一方式时，从 Skill 目录运行 `python scripts/xposts.py login --scope "capabilities:read tasks:read tasks:create assets:read assets:write"`。把进程打印的 `verification_uri` 作为链接展示，请用户登录并允许授权。保持该进程运行，授权成功后复查 status 并继续已有输入。等待期间可交付创作简报或分镜草稿。遇到 401 先区分已配置的 Key 与设备授权，Key 无效时引导通过私密配置更新；设备权限过期或撤销时按 README 重新连接。遇到 403 核对当前权限和资源归属；网络、限流或服务故障按原连接处理。
4. **明确输入、报价与提交。** 读取当前能力的 `input_schema` 和 `limits`，只追问阻塞任务的输入，比如社媒缺平台、链接或关键词，视频缺镜头目标或所选模型要求的时长。已有信息直接使用，可选项用有效默认值并在报价时说明。经用户同意发送指定素材后，运行 `quote FILE --submission-file PLAN`。说明要做什么、用哪些素材或样本、产出数量、最高积分和有效期。用户确认后运行 `submit-approved PLAN --confirm`，保存原计划、幂等键和服务端任务 ID。输入、模型或数量变更时重新报价。余额不足时提供[充值入口](https://www.xposts.cn/quick-recharge.html)，余额更新后按报价状态恢复原任务意图。
5. **跟踪并交付。** 用 `task get TASK_ID` 跟踪同一个任务。在本轮可等待时适度轮询，未结束则明确告诉用户服务端状态、任务 ID 和恢复方式；任务成功后交付实际结果。生成作品用 `download ASSET_ID FILE` 下载并提供可打开的本地文件；社媒任务用返回样本整理来源、数量、缺失字段和结论；失败时报告服务器返回的原因和可执行的下一步。仅受理或预留积分时报告对应状态，实际用量以结算字段为准。受理结果不明时只重试同一计划和幂等键；明确失败后需要新任务时先核价确认。隐藏凭据及私有签名链接。

## 画面与口播拆解

优先调用目录已启用的 `content.video.breakdown`，以返回的输入 schema 判断接受私有素材 ID、分享链接还是两者之一。单个请求只提交一种来源。只有作品详情或评论可查时，可另行执行社媒查询，不能从作品数据推断完整画面和口播。

当前目录未发布整段视频拆解时，可以将授权的本地 MP4 交给 `video-frames VIDEO DIRECTORY --count 6`，用生成的 `DIRECTORY/frames.json` 与 JPEG，或按下面格式引用用户已有的 JPEG。时间值是抽样位置。先检查选中的帧及字幕，再用 `prompt-review status` 检查视觉辅助，取得发送同意后执行 `prompt-review run DIRECTORY/frames.json --confirm`。原视频、音轨和字幕留在本机，此步骤只上传选中的预览帧。完整参数见[安装说明](../README.md)。

```json
{"kind":"video","operation":"derive","frames":[{"seconds":0.5,"file":"opening.jpg"},{"seconds":2,"file":"transition.jpg"}]}
```

把返回的画面建议和用户提供的字幕整理成时间轴：时间点、画面观察、口播引文、镜头作用、可复用结构。留出资料缺失项。没有字幕时将口播标为未知，纯文字没有时间码时标注段落位置。注明稀疏关键帧无法还原完整动作、声音和转场。对传播原因使用推测表述，并注明依据。每条可复用建议保留对应片段。涉及生成时，用用户确认后的新提示词发起独立生成报价。

## 图片和视频

- 图片。核对尺寸、质量、数量和参考图是否受当前模型支持。`upload FILE` 返回可用于 `asset_ids` 的素材 ID，参考素材准备完成后再报价。
- 原创视频。核对当前模型的时长、画幅、分辨率和音频选项。提示词明确镜头动作与节奏，最终字段只用目录 schema 所列字段。
- 参考视频。核对模型支持参考视频且 `limits.reference_video_available` 未关闭。使用有权使用的 MP4，按目录放入 `asset_ids`，显式填写 `person_reference`。围绕结构、节奏或镜头语言构造新提示词。参考视频生成可以独立于拆解进行，生成结果按实际返回交付。

## 社媒查询和样本分析

从链接主域与目标类型选择能力。平台过滤值包括 `tiktok`、`xiaohongshu`、`douyin`、`youtube`、`bilibili`。微信视频号与微信公众号分别核验，目前 `wechat` 目录项为公众号；不能拿公众号任务处理视频号分享链接。小红书图文笔记走作品和评论数据分析。无法识别的平台或分享内容先请用户提供公开链接、作品 ID 或明确目标，不尝试无目录支持的下载。

按 `capability ID` 中的 schema 构造作品、账号、关键词或评论请求。使用成功任务 ID 作为 `social.analyze` 的 `source_task_ids`，按能力 schema 选择 `result_kind`、`group_by` 和指标。标注平台、查询时间、样本量、来源任务 ID、可用字段和结论限制。不同平台的缺失指标保留为未知。每一页新的付费查询、每项样本分析分别报价确认。

对已完成的作品搜索、账号作品或详情任务，可用 `social-batch plan TASK_ID --limit N` 准备评论查询。逐条报价后向用户确认总额度，保存批准参数后执行 `social-batch submit FILE`，用 `social-batch status FILE` 检查每个任务。批处理格式及续跑见[安装说明](../README.md)。

- 抖音近期选题。仅在能力 schema 公开 `publish_time` 和 `sort_type` 时使用新近或高互动筛选。记录每个样本的关键词、窗口、排序和任务 ID。
- 抖音与 TikTok 楼中楼。目录支持时用平台的 `comment_replies` 能力，始终绑定同一作品 `target` 和对应的 `comment_id`。报告用 `parent_comment_id` 关联讨论，续页保留同一组参数。
- 社媒采样报告。先按平台、来源任务类型和数据口径分组，再分析符合 schema 的成功查询。报告附取样时间、筛选条件、去重规则和缺失率；独立呈现不同平台的数据。
