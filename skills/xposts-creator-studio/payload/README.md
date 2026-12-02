# xPosts 创作工坊

需要 Python 3.10 或更新版本。解压后，将包含 `SKILL.md` 的 `xposts-creator-studio` 目录导入支持自定义 Skill 和本地 Python 的客户端，运行命令时以该目录为工作目录。

在[快捷充值](https://www.xposts.cn/quick-recharge.html)完成支付并领取 API Key 后，通过 SeaWork 或所在客户端的私密环境配置把它注入 Python 进程的 `XPOSTS_API_KEY`。也可以使用在 xPosts 工作台独立签发的 Key。使用 `python scripts/xposts.py status` 检测连接。Key 模式默认访问 `https://www.xposts.cn`，另支持用测试 Key 对接本机回环服务。不要把 Key 粘贴到聊天或命令中。要断开时移除环境变量，需要停用 Key 时在 xPosts 密钥管理中撤销。

没有 Key 时可以用设备授权。默认使用官网，也可以通过 `--base-url` 或 `XPOSTS_BASE_URL` 指定自有 xPosts 服务的 HTTPS origin。已有设备授权可继续使用原凭据。打开终端显示的授权链接并批准所申请的权限。

```sh
python scripts/xposts.py login --scope "capabilities:read tasks:read tasks:create assets:read assets:write"
python scripts/xposts.py status
python scripts/xposts.py capabilities --kind social.query --platform youtube --limit 20
python scripts/xposts.py quote quote.json --submission-file submission.json
python scripts/xposts.py submit-approved submission.json --confirm
python scripts/xposts.py task list --limit 20
python scripts/xposts.py logout
```

`quote.json` 包含 `capability_id`、`capability_version` 和 `input`，字段以 `capability ID` 返回的目录为准。报价模式会在新的文件中保存原始输入、报价 ID 和重试标识。确认实际报价后才执行 `submit-approved`。遇到网络异常导致受理结果未知，使用同一文件重试。该文件包含业务输入，应本地保管。已有工作流可继续用 `quote FILE` 与 `submit FILE --idempotency-key KEY`。续页使用相同筛选条件传 `--cursor`，并按新报价确认。

`status` 成功表示当前凭据可读能力目录。遇到 401，检查 Key 是否过期或撤销。遇到 403，核对 `capabilities:read`、`tasks:read`、`tasks:create` 以及上传下载需要的 `assets:write`、`assets:read`，并核对资源所属空间。完整工作流见[能力路由、拆解与社媒分析](references/workflows.md)。

When the service rate-limits a request, the command error or batch receipt can include `retry_after_seconds`. Wait at least that long before retrying.

After a creation task succeeds, use `download ASSET_ID FILE` with a returned output asset ID and the `assets:read` scope. Use a new file path in an existing directory. The script checks the saved asset size before publishing the file. If an existing file occupies the requested path, choose another path. If the transfer is incomplete, retry the same download command to obtain a fresh link.

### Check or derive a prompt

For a local MP4, run `python scripts/xposts.py video-frames clip.mp4 previews --count 6` with FFmpeg on PATH or configure its absolute path as `XPOSTS_FFMPEG_PATH`. The command requires a new output directory, supports videos up to 100 MiB and five minutes, and creates up to eight timestamped JPEG previews and `frames.json`. It works offline without credentials. Review the selected frames before confirming any upload. Supply existing captions separately for speech analysis.

With the `tasks:create` scope, run `prompt-review status` to check availability. Use `prompt-review run request.json --confirm` after confirming which prompt, settings and previews to send. The response contains questions, a plan and an editable prompt. This command does not create a generation task or use creation credits.

```json
{"kind":"image","operation":"review","prompt":"Warm side lighting and a neutral background"}
```

```json
{"kind":"video","operation":"derive","frames":[{"seconds":0.5,"file":"first.jpg"},{"seconds":2.0,"file":"second.jpg"}]}
```

Use `images` for the selected JPEG file paths and optional `image_numbers` to retain their original numbers. Image derivation needs at least one image. Video derivation needs at least one keyframe with a timestamp in ascending order. Image requests may include `mask` as a JPEG preview of the mask. Paths may be absolute or relative to the JSON file. Prepare the selected previews locally before sending. Each JPEG preview is limited to 1024 × 1024 pixels and about 256 KiB, and the encoded request is limited to 6 MiB.

With `assets:read` and `tasks:create`, use `prompt-review run request.json --workspace-assets --confirm` to reuse ready private JPEG previews. Use `image_asset_ids`, `frame_assets` (`seconds` and `asset_id`) or `mask_asset_id` in the request file. The server checks visibility and reads the selected previews. Use a JPEG preview asset ID for each frame, including frames from MP4 sources.

```json
{"kind":"video","operation":"derive","frame_assets":[{"seconds":1.5,"asset_id":"442607a8-8f67-4f61-9c9d-6887e9b9e0bb"}]}
```

### Collect comments from saved works

1. Use `social-batch plan TASK_ID --limit 5` on a completed work search, creator-works query, or work-detail task. The limit accepts 1–20. The plan reads the saved results and current comment capability and returns a `quote_input` for each distinct usable work.
2. Save each `quote_input` as JSON and run `quote` for each selected work. Show the works, number of tasks, sum of the quoted maxima by unit, and expiry times. After confirmation, build a file with an `items` array. Each item has an `idempotency_key` and a `payload`. Copy the quote input into the payload and add its `quote_id` and a unique UUID `client_request_id`. Save this file before submitting.
3. Run `social-batch submit approved.json` and save its JSON receipt. Each row includes the client request ID and its admission status. Authentication, insufficient credit, and rate limits leave subsequent rows marked `not_attempted`. A disconnected response, gateway HTTP 408/499, or server HTTP 5xx leaves that row `unconfirmed`. Other per-work errors are reported alongside accepted rows.
4. Run `social-batch status receipt.json` to read the current task, billing, reconciliation, and result status per work. Use `task get TASK_ID` for the full comments. For uncertain admission, reuse the exact original payload and key. For a task confirmed failed, obtain a new quote and confirmation for that work and submit with new identifiers. Keep the IDs for completed works.

Credentials are encrypted with Windows DPAPI or kept in a user-only directory on POSIX. One local CLI process holds the token store lock to avoid conflicting refreshes. Logout removes the local credential even if the server cannot confirm revocation. In that case, revoke the connection from your web account.

To uninstall, run logout and remove this Skill directory. You may remove the empty xPostsSkill local state directory from LocalAppData on Windows or .local/state/xposts-skill on POSIX. This leaves workspace assets and other application credentials intact.
