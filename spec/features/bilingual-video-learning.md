# 视频原声与双语学习文稿 V1.3

## 使用流程

1. 解析单个视频，选择「音频下载」可将 MP3（默认）、M4A 或原始音频保存到本机。合并源选择原始音频时导出 M4A，保留背景音。独立音轨有语言标识时可指定。
2. 在 AI 区选择「双语文稿」。自动识别原语言，也可指定英语等语言。译文固定简体中文。默认生成双语总结，默认关闭导图。按账号保存本机生成偏好。
3. 文稿来源可选智能混合、自动、仅平台字幕、画面字幕 OCR、快速音频转写。自动模式并行检查字幕和画面。仅勾选允许转写后才会将无字幕片段发送至语音服务。明确选择原声转写仍直接处理。画面在本机识别，文本会发送给已配置的文字模型。
4. 文稿默认双语对照，可切换原文、译文，复制或导出 TXT、SRT、Markdown、JSON。中文原声跳过重复翻译。
5. 通过原有预览联动播放、倍速、段落跳转、高亮和循环。可载入本机音频，文件留在浏览器内。指定音轨时载入对应文件，避免预览默认音轨不符。无可靠时间戳时禁用定位、循环和 SRT。

## 智能混合与阅读分段

| 项目 | 规则 |
|---|---|
| 授权 | 选择智能混合并勾选语音授权，切换来源清除授权。未授权的新请求拒绝执行。完整原语言平台字幕命中时跳过转写和 OCR。 |
| 并发 | 并行检查平台字幕和视频元数据。未命中后并行获取语音与辅助画面。按顺序接收语音分片，展示原文，提取结束后按全文分段并翻译。原语言总结可与剩余翻译并行，中文总结依赖原语言总结。 |
| 时限 | 辅助 OCR 最长 75 秒，语音完成后最多额外等 10 秒，忙时跳过。停止后异步释放临时文件。取消后停止派发，已送达的服务请求可能产生费用。 |
| 历史 | 仅查同用户同解析记录最近 12 个未删除终态任务，比对地址、语言、音轨。复用完成且时间覆盖通过校验的转写，允许复用已取消任务保留的画面字幕。跳过已覆盖前缀的 OCR，可能仍需下载和解码前缀。 |
| 对齐 | 在语音分片内按时间和字符顺序匹配字幕。保留未匹配的语音，词义或数字冲突保留原声文字并提示核对。缺少可靠定位的段落不显示循环。 |
| 阅读 | 智能、短、长的目标分别为 110、60、150 词。前后端用相同的动态规划规则。逐句模式恢复底层条目。单条过长不强拆。切换无需请求模型。 |
| 导出 | TXT 和复制使用当前分组，Markdown 使用智能分组。SRT 保留原始条目时间，仅时间完整时可用。JSON 保留底层条目。 |

### 全文分段和翻译

- word_target 默认 110，可选 60、150。显式 null 保留旧接口按字幕处理。阅读中切换只在浏览器重新分组，不改历史任务。
- 以字幕为最小单位，按全文累计代价最小选择断点。候选段通常不超过目标的 1.45 倍。偏离目标、少于 45 词、句子未结束或问句后切段增加代价。已有话题标记或停顿至少 3 秒降低代价。无空格文字按字数估算。没有额外分段模型请求。
- 缺少时间戳不强拆。段落首尾有可靠时间时可播放整段。逐条定位和 SRT 仍取底层时间。TXT 跟随阅读视图，Markdown 保留生成时分组。
- 最多同时翻译两批，每批 5 段。按段落编号校验并汇报已完成段数和原始字幕数。段内译文数组可对齐时写入对应字幕，只有整段译文时不推测逐句译文。
- 校对翻译、中文总结翻译和原语言总结统一使用文本模型配置，不按供应商或模型名覆盖。LLM_STREAM 默认关闭；LLM_ENABLE_THINKING 未设置时不发送，设置时按布尔值传递。沿用原有请求超时、取消和重试规则。
- MySQL video_summaries.content 的 result.bilingual 新增 word_target、cues、paragraphs[].cue_ids，stats 增加 cue_count 和 paragraph_count。无表、索引或关系变化。Redis 不存文稿，不新增或修改键。旧记录缺少映射时本地重排，回滚前等待任务结束，保留历史 JSON 并回退前后端。
- 离线验收使用 155 条历史字幕。前后端智能模式均为 16 段（82～138 词），短模式 29 段，长模式 12 段。模拟验证 16 段首轮分 4 批。未发起付费模型压测。

### 兼容与验收

- 新增请求值 transcript_source=hybrid，需 allow_speech=true。快速音频沿用 speech，主动选择即使用语音服务。
- MySQL 沿用 video_summaries.content 的 result.bilingual，增加可选 speech_segments、screen_segments（start、end、timestamp、text）、paragraphs[].topic_end 和 stats 中的 reused_audio、reused_screen、speech_precise、panel_frames。直接读已有记录，无新表、列、索引或 Redis 键。历史缺失标记时按时间和长度分组。回滚前等待任务结束，回退前后端，保留旧快照。
- 性能目标为示例视频混合模式 90～150 秒，未做真实付费端到端测速。离线回放 16 个语音分片、133 条画面字幕，112 条匹配到语音，开头时间已恢复为 8:30。匹配数量不代表正确率。
- 专项见 test_hybrid.py 和 bilibiliSession.test.mts。模拟接口验证手机 375、桌面 1280 像素下的授权、段落切换和原文查看。

## 画面识别与并行处理

```mermaid
flowchart LR
    A[解析记录] --> B[原语言平台字幕检查]
    A --> C[视频取流与画面探测]
    B --> D{来源选择}
    C --> D
    D -->|平台字幕完整| E[文稿分段]
    D -->|画面字幕| F[顺序解码与变化检测]
    D -->|未取得字幕且允许转写| G[语音识别]
    F --> H[两个 OCR 线程按时间合并]
    H --> I[全文分段后校对及翻译]
    E --> I
    G --> I
    I --> J[学习文稿及导出]
    E --> K[可选导图]
    H --> K
    G --> K
```

| 环节 | 实现规则 |
|---|---|
| 探测 | 自动模式优先采用能确认语言、首尾空白不超过 max(10 秒, 15% 时长)、内部间隔不超过 max(45 秒, 20% 时长) 的平台字幕。首批画面文稿展示后锁定来源。自动扫描连续开头 90 秒无稳定字幕时结束探测，可手选 OCR 扫描全片。 |
| 取流 | 复用受控视频读取器。优先 720p 以内视频流，HTTP 渐进写入临时文件并通过标准输入解码。无法起播时等本地文件，HLS/DASH 等文件完整后解码。单个源限制 1 GiB，最长视频 4 小时，取流和解码截止时间 1 小时。 |
| 识别 | 项目依赖 rapidocr-onnxruntime 1.4.4，CPU 本地识别。4 帧/秒，默认识别画面下方 45%，可选底部 28% 或自定义起止百分比，高度至少 5%。优先定位浅色居中字幕框，按文字边缘变化识别，稳定框每 12 秒复查。普通区域每 2 秒复查，混合模式无框时降至每秒 1 帧候选。 |
| 顺序与精度 | 每进程同时扫描 1 个视频，2 个 OCR 线程，最多 4 帧在途，按时间收集。低置信度候选经增强重识别，连续相同字幕合并，短于 0.5 秒的结果过滤。画面时间为采样估计，快速闪字、背景文字和移动字幕可能漏识别或误识别。 |
| 增量 | 首条稳定原文即可显示，待全文分段后按批更新译文。OCR 文稿完成后生成总结，导图与文稿收尾并行。沿用原有任务轮询，保持阅读位置。 |
| 回退 | 自动模式无可用文字时，仅在本次允许后转写。已取得画面字幕时，允许对至少 30 秒的空白区间单独转写，每片最长 60 秒，可能需要取得整条音轨。无许可或补录失败时保留画面结果并提示。 |
| 校对 | 文字模型一次返回校对稿和译文。拒绝字母、数字或词序变化，疑似错词保留原文并标注。可查看识别原文，已完成提取的历史版本可直接重新校对和翻译，不重新下载或转写。 |
| 取消 | 检查任务取消、账号和解析记录，停止排队、终止解码并释放任务目录。在途模型请求可能运行至超时，迟到结果不覆盖已取消任务。未完成提取的快照只供阅读，需重新生成。 |

### 新增请求和快照字段

- POST /api/summaries 的 transcript_source 增加 ocr。subtitle_region 取 auto、bottom 或 custom，crop_top 和 crop_bottom 为整数百分比。proofread 在页面默认开启，allow_speech 默认关闭且不跨会话记忆。reproof 与 retry_task_id 配合重校对。
- video_summaries.content 的 result.bilingual 增加 extraction_complete、proofread 和 stats。stats 保存 frames、skipped、calls、uncertain、translated、seconds、first_ms 和可选 speech_rows。paragraphs 增加 raw_text、needs_review。原始输入保留在 transcript。timing 含原语言字幕检查、排队与 OCR 阶段，重叠耗时不累加。
- 本次没有新表、字段、索引、外键或 Redis key。解析缓存及表结构见下节。OCR 复用进程内模型，不缓存帧或跨账号共享文稿。回滚前等任务结束，回退服务与前端，保留旧快照。

## 接口与处理

| 接口 | 约定 |
|---|---|
| POST /api/downloads/plan | media_type=audio，destination=device，compatibility=true，audio_format=mp3 / m4a / original。独立轨用 audio-track:{id}，分离直链复用解析结果。 |
| POST /api/summaries | generation_mode=summary（兼容默认）或 bilingual。source_language=auto，target_language=zh-CN，transcript_source=auto / subtitle / speech / hybrid / ocr，generate_summary=true，可传 audio_track_id、retry_task_id。 |
| GET /api/summaries/{id} | result.bilingual 包含 schema_version、source_language、target_language、source、audio_track_id、precise、paragraphs、summary、generate_summary、warnings。 |
| POST /api/summaries/{id}/cancel | 核对任务访问权，取消本进程双语任务及在途关联导图。 |

- 原文按时间排序，清除重叠滚动内容，保留不同时间的重复说话。按句末、1.5 秒停顿、对话标记和长度合并短字幕。合并建议上限 30 秒、80 词，不拆造单条字幕的时间。
- 每段保存 id、start、end（秒，可空）、original、translation。模型按段返回译文及可选校对结果。每批 5 段附前后文，检查数量、编号、非空译文，格式错误最多再试一次。
- 长文先按约 16000 字分段总结再汇总。先生成原语言总结，再翻译该总结。总结与导图失败不阻断文稿。无文字配置保留原文。
- 原声语言优先选定语言、音轨或平台原声标记。无法确认时按所选来源处理，采用 ASR 语言字段或文本特征。仍无法判断时显示提示，可指定语言重新生成。仅平台字幕模式无匹配项即报错，不用中文反译英文，不使用简介或弹幕。
- 可复用同会话、设备、账号、视频分集、解析记录和凭据版本下仍可读取的已完成默认或指定音轨。海外代理、文件过期、硬链接不可用时独立获取。临时副本随转写任务释放，不跨任务长期缓存。

## 并发与异常

- 原声下载和转写使用同一套 FFmpeg 路径解析。工具缺失时在获取音轨前提示，安装后重启后端再重试。详见[下载交付规格](unified-download-delivery.md#视频原声下载)。

- 同进程同操作人、所属用户及相同请求的运行任务复用。单任务最多同时翻译两批，模型与语音共用进程 3 路限制。
- 文字请求超时 180 秒，瞬时失败最多两次尝试。ASR 连接/读取为 10/120 秒，最多三次尝试，单视频限 4 小时。取消后停止新批次，分片进程检查取消，已发出的外部请求可能持续至返回或超时。
- 按现有任务快照频率保存。重试新建版本，按权限校验原任务、链接和解析记录，仅补缺失翻译与总结。原文尚未取得时需重新生成。中断恢复遵循既有任务规则。
- TXT、SRT 由前端生成。Markdown、JSON 复用已有文件及访问权限。历史版本保留完整原文，不沿用普通总结展示条数限制。

## 数据与回滚

MySQL 沿用以下两张表。解析快照 formats[] 增加可选 language，总结 content 增加 generation_mode 及 result.bilingual。无 DDL、索引、外键或迁移变更。

```sql
CREATE TABLE video_parse_records (
        record_id VARCHAR(64) PRIMARY KEY, user_id BIGINT NOT NULL,
        url TEXT NOT NULL, webpage_url TEXT, title TEXT, platform VARCHAR(100) NOT NULL,
        status VARCHAR(24) NOT NULL, worker_id VARCHAR(255), snapshot JSON NOT NULL,
        created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL, deleted BOOLEAN NOT NULL DEFAULT FALSE,
        INDEX video_parse_owner_time(user_id,deleted,created_at,record_id),
        INDEX video_parse_platform(user_id,deleted,platform,created_at),
        INDEX video_parse_status(user_id,deleted,status,created_at), INDEX video_parse_worker(deleted,status,updated_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE video_summaries (
        task_id VARCHAR(64) PRIMARY KEY, user_id BIGINT NOT NULL, parse_record_id VARCHAR(64),
        webpage_url TEXT, status VARCHAR(24) NOT NULL, worker_id VARCHAR(255), content JSON NOT NULL,
        created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL, deleted BOOLEAN NOT NULL DEFAULT FALSE,
        INDEX video_summary_record(user_id,parse_record_id,deleted,created_at),
        INDEX video_summary_worker(deleted,status,updated_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

按 user_id 和 parse_record_id 关联 video_parse_records.record_id。导图沿用 video_mind_maps.summary_task_id 关联 video_summaries.task_id。历史缺少新增字段时按普通总结读取。

Redis 无新增 key。解析缓存值随 FormatInfo 增加可选字段。

| 项目 | 规则 |
|---|---|
| 模板与示例 | `videodream:video:parse:{owner}:{hash}`，例如 `videodream:video:parse:1001:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef` |
| 类型与值 | String，ParseResponse JSON，formats[] 含 format_id、label、ext、resolution、filesize、has_video、language（如 en，可空）。 |
| TTL 和一致性 | 最多 600 秒，按地址和凭据余期缩短。按用户、URL、凭据或代理版本隔离。解析成功写回，强制刷新移除当前范围，旧值自然失效。双语文稿只读写 MySQL 快照。 |

回滚前等活动任务结束，同步回退前后端，保留历史 JSON 和导出文件，无需删表、清库或清空 Redis。

## 验收目标

- 英语原声配中英文字幕优先英语，仅有中文时转写或提示，无反向伪造。
- 声音与原视频时长一致，文稿无截断，段落编号和原译文一一对应。
- 双语总结顺序正确，部分失败可重试，取消不被迟到结果覆盖，历史可恢复。
- 手机无横向溢出，桌面和手机可切换文稿、导出和试听。普通总结及视频下载保持兼容。

专项用例见 backend/tests/video/test_bilingual.py、frontend/tests/bilibiliSession.test.mts 和 useVideoDownload.test.mts。真实平台、模型识别准确度和设备播放效果需单独实测。

## V1.1 本地验证记录

- 后端画面 OCR、双语、字幕总结、ASR 和计时专项 48 项通过。前端 212 项测试、类型检查及生产构建通过。git diff --check 通过。
- 合成素材经 FFmpeg 验证 MP3、M4A 仅含音轨，独立 MP3 原样保存，合并源按原始选项导出 M4A。
- Chromium 模拟接口与本地 WAV 验证 375 / 1280 像素布局、隐藏译文、总结切换、跳转、倍速、循环和 SRT 文件内容。
- 用户截图识别出完整英文及标点。12 秒合成视频采样 48 帧，跳过 42 帧，6 条字幕起止时间均匹配。模拟翻译在解码结束前启动。375 / 1280 像素下验证了区域选择与原文切换。
- 后端全量检查运行 604 项，29 个错误，6 项跳过。当前 MySQL 账号缺少测试库创建权限，另有 Windows 文件迁移、符号链接相关错误。未改动权限或迁移程序。
- 未调用付费转写或文字服务，未对真实 B 站视频和实体手机验收。
