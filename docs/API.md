# 每日英语听力 · 内容 API 文档

📄 **在线查看**：[github.com/chjam12301-sys/news-etl/blob/main/docs/API.md](https://github.com/chjam12301-sys/news-etl/blob/main/docs/API.md)

---

## 📌 修订日志

| 版本 | 日期 | 状态 | 摘要 |
|---|---|---|---|
| **v3.0.1** | 2026-12-02 | ✅ 可用 | 🔴 **修日语时间轴偏短（必读）**：旧版日语 `timeline` 只覆盖音频前段、`audio.duration` 跟着偏短（实测有篇声明 6.95s / 音频 15.02s），进度条提前走满、字幕越播越快；已重算全部日语音频，`duration` 改为音频真实时长 |
| **v3.0** | 2026-12-02 | ✅ 可用 | 🔴 **日语词素与注音（必读）**：日语详情新增 `morphs[]`（词边界 / 词书形 / 汉字假名读音），正文可逐字注音、核心词按词书形匹配活用形 |
| **v2.9** | 2026-10-14 | ✅ 可用 | 🔴 **可选音色（必读）**：英语等级新增 `audio.alternates[]`（4 个 Kokoro 发音人，含 url/duration/timeline），App 可整篇换音色播放 |
| **v2.8** | 2026-10-14 | ✅ 可用 | 🔴 **换 TTS 引擎（必读）**：edge-tts → Kokoro OSS；`audio.voice` 取值改为 `af_heart`（英）/ `jf_alpha`（日），音频仍为 `.mp3`（48kbps mono），`timeline` 字段与语义不变 |
| **v2.7** | 2026-10-09 | ✅ 可用 | 🔴 **封面图与署名（必读）**：配图改多级图源优先 Unsplash；`image` 增 `provider` / `author` / `source` / `source_url` / `fallback` |
| **v2.6** | 2026-10-09 | ✅ 可用 | 🔴 **音频地址换域名**：由 `cdn.jsdelivr.net` 改为 `pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev`（对象存储） |
| **v2.5** | 2026-10-08 | ✅ 可用 | 新增 `has_translation`，明确告知译文是否可用 |
| **v2.4** | 2026-10-07 | ✅ 可用 | 🔴 **修正 v2.3**：`content_hash` 补入 `cs`/`ce`/`si` 字段 |
| **v2.3** | 2026-10-07 | ⚠️ 已被 v2.4 修正 | 列表项新增 `content_hash`，App 据此判断是否重新下载 |
| **v2.2** | 2026-10-07 | ✅ 可用 | 新增中文译文字段；`image` 改为结构化对象（photo / gradient） |
| **v2.1** | 2026-10-07 | ✅ 可用 | CDN 链接从写死 SHA 改为运行时查询（修「详情无时间轴」） |

> 字段只增不改，**v2.0 的客户端代码无需修改即可跑在 v2.2 上**。

---

## 📌 v3.0.1 · 日语时间轴偏短（数据修正，schema 不变）（🔴 必读）

### 症状

App 上日语详情页的播放器进度条只有几秒（例如 `0:00 / 0:06`），但音频明显还在播；
逐词高亮越走越快、一句话没读完就跳到下一句。

### 根因

Kokoro 的时间戳来自推理时的 `pred_dur`（每帧 600 samples @24kHz）。kokoro 自带的
`KPipeline.join_timestamps` 用 **token.phonemes 的原始字符数**推进帧下标，而
`model.forward` 真正喂进模型的是 `filter(self.vocab.get, phonemes)` 之后的子集。
日语 misaki 会给出 Kokoro 词表里没有的音素（声调、鼻化等），两边长度一对不上，
它就 `if j >= len(pred_dur): break` —— 从那往后**所有 token 都拿不到时间戳**，
被调用方按 `st is not None` 过滤掉。时间轴因此只覆盖音频的前一段，
`audio.duration` 又取自 `timeline[-1].em`，于是两者一起偏短。

实测（CDN payload 声明时长 vs 下载后 ffprobe）：

| 版本 | 声明 | 实际 | 倍数 |
|---|---|---|---|
| article 113 / ja_n5 | 6.95s | 15.02s | 2.16× |
| article 112 / ja_n1 | 9.88s | 48.94s | 4.96× |
| article 114 / ja_n4 | 13.20s | 28.49s | 2.16× |

8 个日语版本里 6 个对不上；英语因为音素全在词表内，未受影响。

### 修复

1. 换成自写的 `_kokoro_chunk_timings`：按**过滤后**的音素数推进帧，永不提前
   `break`；帧不够时给零宽区间而不是丢弃 token；尾部残余帧（`<eos>`）并进最后
   一条，保证时间轴末端精确落在音频总长上。
2. `audio.duration` 改用**音频真实采样数**换算，不再从时间轴倒推。
3. 新增护栏：时间轴明显短于音频直接 `raise`（`no-silent-tts` 的延伸），
   宁可任务失败重试，也不把错位时间轴发出去。

### 第二处根因：boundary 与正文的**对齐**（同日追加）

修完分帧之后仍有 43/395 个日语版本的时间轴只铺到音频的 20%–70%。实测 article
113 ja_n5：`pred_dur` 的 599 帧（=14.975s）与音频完全一致，`_kokoro_chunk_timings`
算出的每条 boundary 时间也是对的，问题出在**把 boundary 对回正文**这一步：

| 引擎输出（misaki） | 正文 | 后果 |
|---|---|---|
| `11月` 写成全角 `１１月` | `11月` | `find` 失败 |
| `34` 念成 `三`/`十`/`四`，`20日` 念成 `二十日` | `34` / `20日` | `find` 失败 |
| 句号 `。` 输出成 ASCII `.` | `。` | **`find('.')` 越过句号找到 `16.5` 的小数点** |

第三条是致命的：cursor 一次跳过二十来个字符，后半段全部错位，虽然「每条 boundary
都有时间」，但落到正文上是揉成一团的（前 88 个字符里前 33 个挤在前 5 秒，最后 3 个
字符摊在后 10 秒）。比「找不到」更难发现，因为时间轴看起来仍然「自洽」。

只修标点还不够：`find` 一旦在某个词上「跳远」，cursor 就再也回不来。article 112
ja_n4 有 119 条 boundary，`find` 只对上 25 条，29.8 秒的时间轴塌成 6.1 秒。

修法（`app/tts.py`）：

- `_align_key`：匹配前做 NFKC + **1:1 标点折叠**（`。→.`、`、→,`、`！→!` …），
  折叠不改变长度，字符下标仍然成立。
- 日语不再用 `find` 猜位置，改走 `_sequence_spans`：把各 boundary 的读音文本拼成
  一条流，与正文做 `difflib.SequenceMatcher` **字符级对齐**。每条 boundary 的起点 =
  它在流里的位置换算到正文，终点 = 下一条的起点。天然单调、不重叠、覆盖全文；
  读音 token（`三`/`十`/`四`）没有对应字符时自动并进相邻词，时间点一个不丢。
- 英语 / edge-tts 仍是「定位不到就丢弃、不猜」，行为不变。

效果：article 113 ja_n5 覆盖率 0.45 → 0.99，article 112 ja_n4 0.03 → 1.00。
全量 395 个日语版本里覆盖率 <0.8 的从 43 个降到 **0**。

### 存量重算怎么筛

`scripts/retime_audio.py --only-bad` 的判据从「时长与体积不符」扩成两条：

1. 声明时长与音频体积换算（MP3 48kbps ≈ 6000 B/s）相差 >18%；
2. **时间轴覆盖率 <0.8**（倒数第二个词的结束时刻 / 音频总长）。

WAV 按 `file_path` 后缀跳过，不再按「体积 >6 倍即视为 WAV」猜 —— 旧判据把 6.1 倍和
14.6 倍的两条真实坏数据当成 WAV 漏掉了。

### 对 App 的影响

- `timeline` 仍然 100% 覆盖全文、`cs`/`ce` 单调递增不重叠、`si` 不变，**schema 未变**。
- `audio.duration` 现在是真实音频时长，会变大；`timeline[-1].em` 与之基本相等
  （可能因尾部插值略大几毫秒，`duration` 取两者较大值，端侧 `lastWordEnd <=
  duration` 的校验不会触发）。
- `content_hash` 因 `tl`（时间轴指纹）与 `dur` 变化而全部更新，App 会自动重取详情。
- 端侧**不需要改代码**。

### 已重算范围

`scripts/retime_audio.py --lang ja` 重跑全部日语版本（音频内容确定性一致，覆盖
同一对象 key；变的是 timeline / boundaries / duration_ms），随后 `rehash` +
`republish`。英语不动。

---

## 📌 v3.0 · 日语词素与汉字注音：`morphs`（🔴 必读）

**日语详情 JSON 新增顶层字段 `morphs[]`：把正文切成词素，每个词素带词书形与
汉字假名读音。App 用它做三件事——汉字注音、核心词按词书形匹配活用形、长按查词精确落点。**

英语详情该字段为 `[]`（英语靠空格分词，不需要）。

| | v2.9 | v3.0 |
|---|---|---|
| `morphs` | 无 | 日语必带（约 40–200 条/篇，+3.8KB） |
| 分词依据 | TTS 发音短语（粗，最长一条 32 字符） | UniDic 词素（词级） |
| 注音 | 无 | `rb[]` 给出汉字区间的平假名 |
| 词表对应 | 只认字面相同 | 词书形也能对上（買う ↔ 買った） |

### 字段

```json
"morphs": [
  {"cs": 0, "ce": 1, "l": "食べる"},
  {"cs": 1, "ce": 3, "rb": [[1, 2, "かえ"]]},
  {"cs": 41, "ce": 43, "rb": [[41, 43, "かいしゃ"]]}
]
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `cs` / `ce` | int | 词在 `text` 里的起止字符下标（左闭右开） |
| `l` | string? | 词书形，**仅当与表层不同才出现**（食べ → 食べる） |
| `rb` | array? | 注音数组，**仅当词含汉字才出现** |

`rb[i]` = `[汉字起, 汉字止, 读音]`。读音是平假名，且只覆盖**汉字部分**：

- `食べ`（表記）→ `[[0, 1, "た"]]`，不是「たべ」——送り仮名不重复标
- `お金` → 词素切成 `お` + `金`，只有 `金` 带 `[[.., .., "かね"]]`
- `今日` → `[[0, 2, "きょう"]]`，熟字訓整词一个读音，**不拆**
- `持ち帰る` → `[[0, 1, "も"], [2, 3, "かえ"]]`，中间假名当锚点分段

### 坐标系

`cs` / `ce` / `rb` 的偏移与 `timeline` **完全同源**：都是 `text` 字段上的
Unicode 码点下标。App 已有「码点 → UTF-16 下标」的换算，直接复用即可，
不要按 UTF-16 去解释这两个字段（emoji 会差 1）。

`text` 是段落换行压成空格的单行文本，与 `timeline` 用的那份完全相同。

### 为什么放在服务端

`今日`=きょう、`大人`=おとな、`一人`=ひとり 这类熟字訓，任何「汉字 → 固定读音」
的规则表都必然注错；`生` 有 せい / しょう / い / なま 四个读音，端侧只能猜。
另外 UniDic 词典约 50MB，双端各背一份不划算，iOS 也没有与 MeCab 对等的实现。

### `content_hash` 变化

`content_hash` 的 payload 里加了 `mx: 1`（**仅日语**）。作用只有一个：
让**存量日语内容重下一次**，否则 App 命中旧缓存，老文章永远拿不到注音。
英语指纹一个字节都没变。

改了注音或分词算法要 bump 这个值来强制刷新；正文没变时不必重算 hash
（morphs 是正文的纯函数）。

### App 侧步骤

1. 解析 `morphs[]`，把码点偏移换算成句内下标（跨出所在段落的直接丢弃）
2. 汉字注音：`rb` 的区间上方居中画平假名；有注音时行高要加高，并把文字压到行框底部
3. 核心词匹配顺序：词素表层全等 → 词书形全等 → 相邻词素拼接 → 旧的字面定位
4. 词表过滤不能用 `text.contains(word)`：活用形（買った）会让整条词表被丢掉

### 兼容

旧客户端不认识 `morphs`，按未知字段忽略即可，行为与 v2.9 完全一致。
没有 `morphs` 的存量日语详情（未重算 hash 的），App 应回退到原有的
TTS 短语匹配，不要报错。

---

## 📌 v2.9 · 可选音色：`audio.alternates`（🔴 必读）

**每个英语等级现在最多附 4 个可选发音人。`audio.alternates[]` 列出它们
（音频 URL + 词级时间轴），App 可整篇换音色播放并保持高亮。**

| | v2.8 | v2.9 |
|---|---|---|
| `audio` | 单个默认音色 | 增 `alternates[]`（可选，最多 4 个） |
| 音色 | `af_heart` | `af_bella` / `am_michael` / `bf_emma` / `bm_george` |
| 作用域 | — | **仅英语 5 个等级**（日语、`ja_*` 无 `alternates`） |
| 引擎 | Kokoro | 同为 Kokoro（与默认音色同源） |

`audio.alternates[i]` 与默认 `audio` **同构**：`voice` / `url` / `duration` / `size_bytes` /
`engine` / `word_count` / `has_timeline`，另加一个 **`timeline_url`**。

**时间轴不内联**：每个可选音色的词级时间轴是一个**独立 JSON 文件**，与音频同样放在对象存储、
URL 永久稳定：

```
alternates[i].timeline_url = "https://<base>/timeline/{article_id}/{level_code}_{voice}.json"
```

内容是**词级数组**，与顶层 `timeline` 完全同 schema（`i/w/cs/ce/sm/em/si`）。

> `timeline_url` **只在 `has_timeline` 为 true 时出现**。没有词级时间轴的可选音色
> 不会输出该字段（否则 App 会去拉一个必然 404 的 JSON）——判据用 `has_timeline`。

> 为什么不给内联：4 份时间轴会让最大等级（en_c1）的详情从 ~59KB 涨到 ~217KB，
> 而用户绝大多数时候**不会切音色** —— 内联等于让所有人每次下详情都多付 3~4 倍流量。

```
audio.alternates = [
  { "voice": "af_bella",   "url": "…/en_b1_af_bella.mp3",   "duration": 53.9, "size_bytes": 312000,
    "word_count": 181, "has_timeline": true,
    "timeline_url": "…/timeline/66/en_b1_af_bella.json" },
  …
]
```

**App 侧要做的**

1. 换音色播放：用 `alternates[i].url` 换音频源；高亮则**按需**拉 `alternates[i].timeline_url`
   （建议缓存，key 用 `voice + content_hash`）；
2. 若不做这个功能：**忽略 `alternates` 即可**（字段只增不改，老客户端不受影响）。

**硬约束 / 注意**

- 可选音色是**异步补全**的：生成排在四阶段发布**之后**（不能拖累当天内容发布），补完再发一次；
  没有新增时不重复发布。⇒ **新文章的首发详情里可能还没有 `alternates`**，稍后才出现。
  App 必须容忍 `alternates` **缺失或不足 4 个**，**不要写死 4**。
- 可选音色变化（新增/下架/重新生成）会**改变 `content_hash`**，App 会据此重新下载详情——
  这与文档其它章节「内容更新只看 content_hash」的契约一致，无需额外强刷逻辑。
- 只覆盖**英语**等级；日语等级没有可选音色。
- 路径规则：音频 `audio/<article_id>/<level_code>_<voice>.<ext>`、时间轴
  `timeline/<article_id>/<level_code>_<voice>.json`。扩展名以实际返回为准（MP3 编码器不可用时
  音频会退化为 `.wav`），**按 URL 取用，不要自己拼**。

---

## 📌 v2.8 · 换 TTS 引擎：edge-tts → Kokoro OSS（🔴 必读）

**合成引擎从微软 edge-tts 换成了 CI 内自托管的 Kokoro OSS。`audio.voice` 的取值变了、
音频听感也变了；但 `timeline` 的字段与语义完全不变，App 的高亮/跟读逻辑无需改动。**

| | 旧（v2.7 及以前） | 新（v2.8） |
|---|---|---|
| 引擎 | 微软 edge-tts（云端在线） | Kokoro-82M OSS（CI 内自托管推理） |
| `audio.engine` | `edge-tts` | `kokoro` |
| 音色（英） | `en-US-AriaNeural` | `af_heart` |
| 音色（日） | `ja-JP-NanamiNeural` | `jf_alpha` |
| 音频格式 | MP3，24kbps mono | **MP3，48kbps mono**（`.mp3` 后缀不变） |
| `timeline` | 词级（`cs/ce/s/e/w`） | **同结构、同语义**（切词粒度可能略有差异） |
| 其余字段 | — | 一律不变 |

**为什么要换**

edge-tts 依赖微软的在线语音服务，在 **GitHub Actions（数据中心 IP）实测被 `403` 拒绝**
（微软对数据中心出口做风控），线上无法稳定产出音频。Kokoro 是本地推理的开源模型，
不调任何外部 TTS 服务，从根上消除了这个单点。

**硬约束**

1. 音频一律 **MP3 48kbps 单声道**（控体积与流量，勿要求无损/高码率）；
2. `timeline[i]` 仍是 `{cs, ce, s, e, w, si}`，**字段只增不改**，App 高亮/跟读无需改；
3. `audio.url` 仍是 R2 地址、仍以 **`.mp3`** 结尾 —— 白名单与拼地址规则都不变。

**一次性影响**：因音色/音频变化，所有版本的 `content_hash` 会刷新，App 会判定「内容已更新」
并重新拉取一次音频（属预期、一次性）。

**App 侧要做的**

1. **不要写死 `engine` / `voice` 取值**。若代码里用 `edge-tts` / `en-US-AriaNeural` /
   `ja-JP-NanamiNeural` 做展示或缓存 key，改为读接口返回的 `audio.engine` / `audio.voice`；
2. 音频**听感会变**（换了发音人），属预期，QA 按新音色验收；
3. 时间轴相关代码**不用动**。

**上线顺序**

```
后端切 Kokoro（已上线）  →  App 只要没写死旧音色名，就无需任何改动
```

**后端已替你做好的**

- 音频统一压成 MP3（体积约为原始 WAV 的 1/8），`duration` / `word_count` 与实际音频一致；
- 英文、日文**都产出词级**时间轴（日文此前依赖微软分词，现由 Kokoro/misaki 分词，切分更贴近原文词块）；
- `audio.url` 继续走 R2 对象存储，`.mp3` 后缀不变。

---

## 📌 v2.7 · 封面图与署名（🔴 必读）

**封面图换了图源，`image` 结构变了，署名必须显示在图上 —— 不显示会违反 Unsplash
API 条款、key 会被吊销，届时全部封面回退占位块。**

| | 旧（v2.2） | 新（v2.7） |
|---|---|---|
| `image` 字段 | `type` / `url` / `credit` | 增 `provider` / `author` / `source` / `source_url` / `fallback` |
| 图源 | Openverse 单一来源 | `unsplash → pexels → wikimedia → openverse` 多级降级 |
| 署名 | 一行纯文本 | **「作者名」和「图源名」两个词各自是链接** |
| 取不到图 | 无兜底 | `fallback` 渐变块，App 直接画 |
| `image_url` | 裸字符串 | **保留**（老客户端不中断），但不含署名 |

**为什么要换**

Openverse 是单点，实测存在整体连不通的情况，一挂就**全线缺图**；
Unsplash 的图库视觉质量明显更好，封面观感更接近商业产品。

**三条红线（违反即违规）**

1. **必须署名**：展示图片时给出摄影师与图源，并回链 —— Unsplash License 不强制，
   但 **API Guidelines 强制**；
2. **必须 hotlink**：只能用接口返回的 `url` 直接加载，**不能下载转存到自己的 CDN/OSS**；
3. **不得另存分发**：不能把图片打包进 App 资源或离线包。

**署名的标准渲染**

```
Photo by 作者名 on 图源名
           └─ 链 credit_url（摄影师主页）
                        └─ 链 source_url（图片详情页）
```

> Photo by <u>Annie Spratt</u> on <u>Unsplash</u>

两个链接都已带 `utm_source` / `utm_medium`，**原样使用，不要改写**。

**App 侧要做的**

1. 改用 `image` 对象（不要再用 `image_url`，它拿不到署名）
2. 作者名 → `credit_url`，图源名 → `source_url`，两处各自可点
3. 图片加载失败 / 超时（建议 8s）→ 画 `image.fallback` 渐变块，**不要白屏**
4. 列表页与详情页共用同一个 `image` 对象，别在详情页自行重建

**上线顺序（强依赖）**

```
App 改造上线  →  后端配置 UNSPLASH_ACCESS_KEY  →  封面切到 Unsplash
```

后端没配 key 时不会产出 Unsplash 图（自动降级到 Wikimedia / Openverse / 渐变块），
所以**可以先发 App**。反之若先开 key 而 App 还没署名，线上就是「用了图不署名」的违规状态。

**后端已经替你做好的**

hotlink 取图、署名文本生成、`utm` 回链拼装、选图后触发 `download_location` 计数、
图源白名单过滤（非图库的媒体原图一律降级为占位块）。

> 完整需求与验收清单见 [APP-封面图需求.md](./APP-封面图需求.md)。

---

## 📌 v2.6 · 音频地址换域名（🔴 必读）

**`audio.url` 的域名变了，请改白名单：**

| | 旧 | 新 |
|---|---|---|
| 域名 | `cdn.jsdelivr.net` | `pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev` |
| 形态 | `…/content/audio/<article_id>/<level>.mp3` | `…/audio/<article_id>/<level>.mp3` |

**其余字段一律没变** —— `duration` / `size_bytes` / `voice` / `word_count` /
`has_timeline` 的含义和取值口径全部照旧，只是 `url` 换了 host。

**为什么要换**

音频占 214MB，JSON 只有 17MB。jsDelivr 对单个 GitHub 仓库有 **50MB 硬上限**，
超限后**任何此前没取过的新路径都会返回 403**
（`Package size exceeded the configured limit of 50 MB`）——
表现是「老文章能看，新文章一进去就 404」。所以音频必须搬出 Git，
改由对象存储（Cloudflare R2）提供，仓库只留 JSON。

**为什么 URL 不带 commit SHA、也不会变**

```
旧: https://cdn.jsdelivr.net/gh/<repo>@<40位commit>/content/audio/31/en_a1.mp3
新: https://pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev/audio/31/en_a1.mp3
```

对象存储的地址是**永久稳定**的，跟仓库 commit 无关。因此：

- **不要**把 `audio.url` 里的 commit 当版本号 —— 里面没有了
- 内容更新仍然只看 `content_hash`：音频重新生成 → `size_bytes` / `duration` /
  `timeline` 变 → `content_hash` 变 → App 重新下载
- 也就是说，**你原有的 `content_hash` 判断逻辑完全不用改**

> ⚠️ 域名 `pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev` 是**固定常量**，
> 文中所有示例都用同一个值。它是桶创建时 Cloudflare 分配的，不会变，
> 也不需要 App 去推导或替换（若日后换成自定义域名，会另发一次公告）。

**App 侧要做的**

1. 音频域名白名单加上上面那个完整域名（按后缀匹配就写 `*.r2.dev`，
   这里的 `*` 是通配符，不是占位符）
2. 如果你按 URL 字符串做了本地缓存 key，改成按 `content_hash` 或
   `article_id + level_code` 做 key —— 否则同一份音频会因为 URL 变了而重复下载
3. 直接读 JSON 里的 `audio.url` 即可，不要自己拼地址

**`<article_id>` 不是连续的**

历史上有文章被清理过，所以 ID 序列存在断档（当前 1~32 之间 **没有 2 号**）。
这是正常的：**没有任何详情或音频引用 2 号**，不会出现取不到的链接。
请始终以索引里的 `article_id` 为准，不要假设它是连续自增的。

---

## 📌 v2.5 · has_translation（明确告知译文有无）

**列表项与详情都多了 `has_translation`（布尔）**：

```json
{ "title_zh": "石油公司请求最高法院叫停气候诉讼",
  "has_translation": true }
```

**为什么要加**

中文译文只在 LLM 改写成功时才有。若 LLM 调用失败，内容会降级为
**原文裁剪** —— 那份数据没有译文，但此前接口没有任何字段能说明这一点，
App 只能显示原文却不知道是「接口没给」还是「自己没接对」。

`has_translation` 的判定：标题与段落译文都非空，**且段数与正文对齐**。

**用法**

```javascript
if (item.has_translation) {
  // 列表页可展示译文摘要；详情页渲染双语对照
} else {
  // 只显示原文，不要留空白翻译区
}
```

⚠️ **仍需保留原有的空值容错** —— 字段是新增的，老版本数据没有它。

**关于「普遍没有译文」的说明**

线上 240 份详情中 227 份有译文（94.6%）。少数缺译文的是**降级产物**，
成因有二，已分别修复：
- 早期数据（10-06 那批）在中译功能上线前生成
- 原文整段无空行时切分退化，已改为按句号二次切分；
  同时降级路径不再静默，会打 warning 并可据 `degraded` 标记识别

---

## 📌 v2.4 · 🔴 content_hash 修正（漏了高亮字段）

**如果 App 已在用 v2.3 的 `content_hash`，本版本会让全部 hash 值变化**，
需要清一次本地缓存重新拉取。原因见下。

**v2.3 的问题**

v2.3 的时间轴指纹只取了 `[w, sm, em]`，**忽略了 `cs` / `ce` / `si`**。
当时的理由是「字符偏移不影响跟读」—— **这个判断是错的**：

| 字段 | App 侧用途 | 漏掉的后果 |
|---|---|---|
| `cs` / `ce` | `text.slice(cs, ce)` 标 range，**决定高亮落在哪一段字符** | 上游改了偏移而 App 沿用旧数据 → **高亮错位** |
| `si` | **句循环** / 分句播放的分组依据 | 分组错误 → 循环跳句 |

结论：凡是 App 用到的字段，都必须纳入指纹。

**修正后**

```python
timeline_fingerprint = sha256([
    [w["w"], w["sm"], w["em"], w["cs"], w["ce"], w["si"]]   # ← 六个字段全纳入
])
```

**不变的部分**（v2.3 的设计依然成立）

| 变化 | hash | 说明 |
|---|---|---|
| 正文 / 译文 / 词汇表变化 | 🔄 变 | |
| 音频时长、体积、音色变化 | 🔄 变 | |
| 时间轴 `w` / `sm` / `em` 变化 | 🔄 变 | |
| **时间轴 `cs` / `ce` 变化** | 🔄 **变** | 🆕 本次修正 |
| **时间轴 `si` 变化** | 🔄 **变** | 🆕 本次修正 |
| 换配图 | ⭕ 不变 | 配图不是内容 |
| 全局 commit SHA 变化 | ⭕ 不变 | 别的文章更新所致 |

---

## 📌 v2.3 · content_hash（增量下载判断）

**列表项** 与 **详情** 都多了 `content_hash`（16 位 hex 字符串）：

```json
{ "content_hash": "856469a0d8be4189" }
```

**为什么不能只看 URL 里的 commit SHA**

CDN 的 SHA 是**全局**的：今天新增了另一篇文章，所有文章 URL 里的 SHA 都变了，
但老文章内容一个字都没动。App 若只看 SHA 会把全部内容重拉一遍。

`content_hash` 是**单篇粒度**的 —— 只有这篇真的变了才变。

**哪些变化会改 hash**

| 变化 | hash | 说明 |
|---|---|---|
| 正文改一个标点 | 🔄 变 | |
| 段落增删 | 🔄 变 | |
| 中文译文修改 | 🔄 变 | |
| 词汇表修改 | 🔄 变 | |
| 音频时长/体积变化 | 🔄 变 | |
| 换 TTS 音色 | 🔄 变 | 音频文件不同 |
| 时间轴微调（词或时间戳） | 🔄 变 | 跟读高亮会不同 |
| **音频丢失** | 🔄 变 | 从有到无 |
| 换配图 | ⭕ **不变** | 配图不是「内容」，不该触发重下 |
| 全局 commit SHA 变化 | ⭕ **不变** | 别的文章更新所致 |
| ~~时间轴字符偏移 `cs/ce`~~ | ~~⭕ 不变~~ | ❌ **已修正，见 v2.4** |

**App 用法**

```javascript
const remote = item.content_hash;
const local = await store.getLocal(item.version_id);

if (local?.content_hash === remote) {
  // 内容没变，直接用本地，连详情都不用拉
} else {
  // 变了 → 拉详情（正文/译文/词汇表）+ 音频
  const detail = await fetch(item.detail_url).then(r => r.json());
  await store.save(item.version_id, { ...detail, content_hash: remote });
}
```

> ⚠️ **首次使用**：本地没有该篇记录时，一律视为「不同」，正常下载。
> 建议在本地存储 `content_hash` 时与详情 JSON 一起保存。

**实现要点**

- 计算在**音频生成之后**进行，确保 hash 与实际音频一致
- 空字符串与 `None` 等价处理，避免生成器差异造成假变化
- 序列化用 `sort_keys=True`，保证同样内容得到同样 hash

---

## 📌 v2.2 · 中文译文与 CC0 配图

**新增字段**（向后兼容）

| 位置 | 字段 | 说明 |
|---|---|---|
| 列表项 | `title_zh` | 标题中文翻译 |
| 列表项 | `lead_zh` | 导读中文翻译 |
| 列表项 | `preview_zh` | 正文首段中文预览，可直接作列表摘要 |
| 详情 | `title_zh` / `lead_zh` | 同上 |
| 详情 | `paragraphs_zh` | 与 `paragraphs` **一一对应**的中文翻译 |
| 详情 | `body_zh` | 整篇中文（段落以 `\n\n` 分隔） |
| 列表 + 详情 | `image` | ⚠️ **结构变了**，见下 |

**⚠️ `image` 两种形态，App 必须分支处理**

`type: "photo"` —— 真实 CC0 图片（Openverse，可商用）：

```json
{
  "type": "photo",
  "url": "https://live.staticflickr.com/3913/14334624106_a9bcc306a9_b.jpg",
  "credit": "Bernard Spragg · cc0 1.0 · via flickr"
}
```

`type: "gradient"` —— 没抓到 CC0 图时的渐变色块：

```json
{
  "type": "gradient",
  "from": "hsl(285, 42%, 62%)",
  "to": "hsl(323, 46%, 48%)",
  "label": "TECH",
  "seed": "96a25f2962ae"
}
```

渲染要点：`photo` 显示实图 + `credit` 小字，加载失败建议降级到 `gradient`；
`gradient` 用 `from/to` 画渐变 + 叠 `label`。配色由标题哈希生成，同一篇永远同色。

**中文译文的约定**

- `paragraphs_zh` 与 `paragraphs` **长度必须一致、顺序一一对应**
- 生成时若降级（无 LLM），这些字段会是 `""` 或 `[]` —— **App 必须容错**

**新增的版本自证字段**

`index.json` 顶层多了 `version`，用于判断是否命中 CDN 旧缓存：

```json
{
  "version": {
    "published_at": "2026-10-06T17:09:45Z",
    "content_hash": "f39f4df26d73"
  }
}
```

若 `published_at` 明显早于当前时间 → 拿到的是旧缓存。

**中日对照实例**

| 字段 | 内容 |
|---|---|
| `title` | 石油大手、気候訴訟を止めたい——最高裁で弁論 |
| `title_zh` | 石油巨头想让气候诉讼停下来，最高法院开庭辩论 |

---

## 📌 v2.1 · CDN 链接改为运行时查询

**问题现象**：客户端反馈「线上数据缺少时间轴」。

**根因**：jsDelivr 对**分支名** `@main` 缓存很久，返回几小时前的旧数据。实测四个 CDN 节点有三个返回旧版：

| 节点 | `@main` 返回 |
|---|---|
| `cdn.jsdelivr.net` | timeline = 0（旧） |
| `fastly.jsdelivr.net` | timeline = 0（旧） |
| `gcore.jsdelivr.net` | timeline = 0（旧） |
| `@<commit>` | **timeline = 189（正确）** |

**修复**：Base URL 不再写死，改为运行时查 commit SHA。

```javascript
// 🔴 运行时取最新 SHA，不要写死、也不要用 @main
const REPO = "chjam12301-sys/news-etl";
const { sha } = await fetch(`https://api.github.com/repos/${REPO}/commits/main`)
  .then(r => r.json());
const BASE = `https://cdn.jsdelivr.net/gh/${REPO}@${sha}/content`;

// 之后正常拉取
const index = await fetch(`${BASE}/index.json`).then(r => r.json());
const detail = await fetch(index.latest.versions.en[0].detail_url).then(r => r.json());
```

索引里的 `detail_url` / `audio.url` **本身就带 SHA**，拿到后直接用、可永久缓存。

> ⚠️ **不要用 `raw.githubusercontent.com` 的 `ETag` 当 SHA** —— 那是 blob SHA（文件级），
> jsDelivr 认commit SHA，用 blob SHA 会全部 404。

**本文档相应改动**

| 位置 | 改动 | 重要度 |
|---|---|---|
| 一、三步接入 | Base URL 新增取 SHA 的两步 | 🔴 **必改** |
| 二、首页索引 | 路径 `/data/index.json` → `/index.json` | 🟡 注意 |
| 十、完整流程 | 流程图路径同步 | 🟡 注意 |
| 十四、自检清单 | 新增「Base URL 用运行时 SHA」 | 🟡 建议 |

**实测结果**

```
GET  {BASE}/index.json                        → 200, en 5 条 / ja 5 条
GET  index.latest.versions.en[0].detail_url   → 200, timeline 189 词，对齐 0 错位
HEAD index.latest.versions.en[0].audio.url    → 200, 434 KB
```

---

## 🔴 先看这两个坑

>📌 **v2.1 更新**：坑二已改写，务必读完。

### 坑一：高亮必须用 `text`，不能用 `body`

```javascript
detail.text.slice(w.cs, w.ce) === w.w   // ✅ 始终成立
detail.body.slice(w.cs, w.ce)            // ❌ 多段正文一定跳字
```

`text` 是段落换行**压成空格**后的单行版本，时间轴的 `cs/ce` 就是按它算的。
`body` 保留了 `\n\n`，用它做偏移会错位。实测 189 词零错位，该契约有测试锁死。

---

## 一、三步接入

> 📌 **v2.1 改动**：Base URL 不再写死，改为**运行时从 GitHub API 取 SHA**。

```javascript
const BASE = "https://cdn.jsdelivr.net/gh/chjam12301-sys/news-etl@<commit>/content";  // ← commit 见文档开头

// ① 首页列表（必须加时间戳绕过 CDN 缓存）
const index = await fetch(`${BASE}/data/index.json?t=${Date.now()}`).then(r => r.json());
index.latest.versions.en   // 英语 5 条（level 1→5）
index.latest.versions.ja   // 日语 5 条
index.levels               // 等级字典，启动时缓存

// ② 详情（点进某篇）
const detail = await fetch(item.detail_url).then(r => r.json());
detail.paragraphs          // 段落数组，分段渲染
detail.paragraphs_zh       // 与 paragraphs 一一对应的中文翻译
detail.text// 🔴 逐词高亮用这个
detail.timeline            // 逐词时间轴
detail.vocab               // 词汇表（已含中文释义）

// 中文与配图（v2.2 新增，均可能为空，需容错）
detail.title_zh|| item.title_zh      // 中文标题
detail.image                        // { type: 'photo' | 'gradient', ... }

// ③ 播放
player.src = item.audio.url;
```

---

## 二、首页索引

> 📌 **v2.1 改动**：入口路径改为 `/index.json`（短路径，少一层 `data/`）

### `GET /index.json`（等价于 `/data/index.json`）

```json
{
  "service": "每日英语听力 · 内容后台",
  "generated_at": "2026-10-06T15:16:47+00:00",
  "dates": ["2026-10-06"],
  "base_url": "https://cdn.jsdelivr.net/gh/chjam12301-sys/news-etl@{sha}/content",
  "index_url": ".../data/index.json",
  "levels": [
    { "code": "en_a1", "label": "A1 入门", "lang": "en", "level": 1 },
    { "code": "ja_n1", "label": "N1 上級", "lang": "ja", "level": 5 }
  ],
  "latest": {
    "date": "2026-10-06",
    "versions": {
      "en": [],
      "ja": []
    }
  }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `dates` | string[] | 有内容的日期（倒序），可做历史归档 |
| `levels` | object[] | **等级字典（10 个），App 启动时缓存**，不要硬编码 |
| `latest.date` | string | 最新一天，`YYYY-MM-DD` |
| `latest.versions.en` | object[] | 当天英语内容，按 level 升序 |
| `latest.versions.ja` | object[] | 当天日语内容，同上 |

> `latest` **只有一天**。查历史用下一节的按日索引。

### `GET /archive.json`（加载更多专用，等价于 `/data/archive.json`）

只回答「保留期内还有哪些日期可以往回翻」。**不要用 `/index.json` 的 `dates` 做分页**
——它同时承担首屏窗口，会随首屏需要变化；翻页请只认这个文件。

```json
{
  "service": "daydaynews",
  "generated_at": "2026-10-29T04:35:00+00:00",
  "count": 14,
  "newest": "2026-10-29",
  "oldest": "2026-10-16",
  "dates": ["2026-10-29", "2026-10-28", "..."],
  "retention_days": 14,
  "base_url": ".../content",
  "contract": "..."
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `dates` | string[] | 可回看的日期，倒序；**不含任何正文** |
| `newest` / `oldest` | string | 首尾日期，用于和本地已有日期求差集 |
| `count` | int | 共几天 |
| `retention_days` | int | 服务端保留期；超出的日期已删除，不会再有 |

用法约定：

- 点「加载更多」时才拉，一天最多一次，可落盘复用；
- **用日期做游标，不要用页码**：日期每天前移，同一页码会指向不同内容；
- 清单里没有的日期就是确实没有了（已过保留期），不要再回头试；
- 与 `/index.json` 在同一次发布里写出，且发布前会校验「索引里的每一天都在清单里」。

---

## 三、按日索引

### `GET /data/{YYYY-MM-DD}/index.json`

例如 `GET /data/2026-10-06/index.json`

```json
{
  "date": "2026-10-06",
  "generated_at": "2026-10-06T15:16:47+00:00",
  "article_count": 1,
  "version_count": 10,
  "articles": [
    {
      "article_id": 1,
      "source": "arstechnica",
      "source_url": "https://arstechnica.com/...",
      "topic": "tech",
      "published_date": "2026-10-06",
      "published_at": "..."
    }
  ],
  "versions": {
    "en": { "en_a1": [], "en_a2": [], "en_b1": [],
            "en_b2": [], "en_c1": [] },
    "ja": { "ja_n5": [], "ja_n4": [], "ja_n3": [], "ja_n2": [], "ja_n1": [] }
  }
}
```

**按语言 + 等级两级分组** —— 切换等级时直接取，**无需额外请求**：

```javascript
const day = await fetch(`${BASE}/data/${index.latest.date}/index.json`).then(r => r.json());
const item = day.versions.ja.ja_n3.find(x => x.article_id === currentId);
```

---

## 四、列表条目

```json
{
  "version_id": 1,
  "article_id": 1,
  "level_code": "en_a1",
  "lang": "en",
  "level": 1,
  "level_label": "A1 入门",

  "title": "OpenAI agents tried to hack Wikipedia tools",
  "lead": "Wikipedia says OpenAI computer programs did bad things...",
  "preview": "Wikipedia said this on Monday. OpenAI agents tried to hack...",

  "topic": "tech",
  "source": "arstechnica",
  "source_url": "https://arstechnica.com/security/...",

  "image": {
    "type": "photo",
    "url": "https://images.unsplash.com/photo-1?ixid=XYZ&w=1600&q=75&fm=jpg&fit=max",
    "provider": "unsplash",
    "credit": "Photo by Annie Spratt on Unsplash",
    "author": "Annie Spratt",
    "credit_url": "https://unsplash.com/@anniespratt?utm_source=daily-english-news&utm_medium=referral",
    "source": "Unsplash",
    "source_url": "https://unsplash.com/photos/abc123?utm_source=daily-english-news&utm_medium=referral",
    "fallback": { "type": "gradient", "from": "hsl(285, 42%, 62%)", "to": "hsl(323, 46%, 48%)", "label": "TECH" }
  },

  "published_date": "2026-10-06",
  "word_count": 168,
  "reading_minutes": 0.8,

  "has_audio": true,
  "audio": {
    "id": 1,
    "url": "https://pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev/audio/1/en_a1.mp3",
    "duration": 73.587,
    "size_bytes": 445248,
    "engine": "kokoro",
    "voice": "af_heart",
    "word_count": 189,
    "has_timeline": true,
    "alternates": [
      { "voice": "af_bella",   "url": "https://pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev/audio/1/en_a1_af_bella.mp3",   "duration": 74.1, "size_bytes": 448000, "engine": "kokoro", "word_count": 189, "has_timeline": true },
      { "voice": "am_michael", "url": "https://pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev/audio/1/en_a1_am_michael.mp3", "duration": 72.3, "size_bytes": 437000, "engine": "kokoro", "word_count": 189, "has_timeline": true }
    ]
  },

  "detail_url": "https://cdn.jsdelivr.net/.../content/data/versions/1.json"
}
```

| 字段 | 说明 |
|---|---|
| `version_id` | **这个等级的版本 id**，详情/时间轴都用它 |
| `article_id` | **文章 id**，同一篇有 10 个等级（5 英 + 5 日） |
| `level` / `level_code` | 等级数字（1–5）与等级码 |
| `image` | `type=photo` 有实图；`type=gradient` 用 `from/to/label` 画渐变块 |
| `audio.duration` | 秒 |
| `audio.word_count` | 时间轴词数（== `timeline` 长度） |
| `detail_url` | **完整可直接 fetch 的地址** |

---

## 五、配图渲染

> 📌 **v2.2 新增**：本节整体新增，`image` 字段结构在 v2.1 时是裸字符串。

### v2.7 变更（2026-10-09）

配图从「单一 Openverse 图源」改为**多级图源降级，优先 Unsplash**。

| 变更 | 说明 |
|---|---|
| 新增 `provider` | 图源标识：`unsplash` / `pexels` / `wikimedia` / `openverse` |
| 新增 `author` | 作者名，供署名拼接 |
| 新增 `source` / `source_url` | 图源显示名与图片详情页（署名里「on Unsplash」指向它） |
| 新增 `fallback` | 渐变兜底块，图片取不到时直接画它 |
| `credit` | 仍是署名全文，但 App 需按下方格式把两个词做成链接 |
| `image_url` | **保留不变**，老客户端不会中断 |

**迁移**：只读 `image_url` 的老客户端能继续跑，但**拿不到署名**，
上线 Unsplash 前必须切到 `image` 对象。详见 [APP-封面图需求.md](./APP-封面图需求.md)。

`image.type` 有两种取值，**App 必须分支处理**：

### `type: "photo"` —— 真实图片

```json
{
  "type": "photo",
  "url": "https://images.unsplash.com/photo-1?ixid=XYZ&w=1600&q=75&fm=jpg&fit=max",
  "provider": "unsplash",
  "credit": "Photo by Annie Spratt on Unsplash",
  "author": "Annie Spratt",
  "credit_url": "https://unsplash.com/@anniespratt?utm_source=daily-english-news&utm_medium=referral",
  "source": "Unsplash",
  "source_url": "https://unsplash.com/photos/abc123?utm_source=daily-english-news&utm_medium=referral",
  "fallback": {
    "type": "gradient",
    "from": "hsl(285, 42%, 62%)",
    "to": "hsl(323, 46%, 48%)",
    "label": "TECH",
    "seed": "96a25f2962ae"
  }
}
```

| 字段 | 说明 |
|---|---|
| `provider` | 图源标识：`unsplash` / `pexels` / `wikimedia` / `openverse` |
| `credit` | 署名全文，**必须显示在图片上或紧邻图片**（兜底文案） |
| `author` | 作者名 |
| `credit_url` | 摄影师主页（已带 utm） |
| `source` | 图源**显示名**，如 `Unsplash` |
| `source_url` | 图片详情页（已带 utm） |
| `fallback` | 渐变兜底块，`onError` 时直接画它，永不空白 |

### 署名的标准渲染

```
Photo by 作者名 on Unsplash
           └─ 链 credit_url      └─ 链 source_url
```

**「作者名」和「Unsplash」这两个词各自是下划线超链接**，其余为纯文本：

> Photo by <u>Annie Spratt</u> on <u>Unsplash</u>

完整需求见 [APP-封面图需求.md](./APP-封面图需求.md)。

> ⚠️ **署名是 API 合规要求，不是可选项**（Unsplash License 不强制，但
> Unsplash **API Guidelines 强制**：必须署名摄影师 + Unsplash 并回链）。
> 图片走 **hotlink**，不要下载转存到自己的 CDN —— 这也是 Unsplash 的硬性规则。

### `type: "gradient"` —— 渐变色块

```json
{
  "type": "gradient",
  "from": "hsl(285, 42%, 62%)",
  "to": "hsl(323, 46%, 48%)",
  "label": "TECH",
  "seed": "96a25f2962ae"
}
```

配色由 `topic + title` 哈希生成，**同一篇永远同色**，视觉稳定。

### App 端必做的三件事

| # | 必做 | 不做会怎样 |
|---|---|---|
| 1 | **署名可见且两处可点**：作者名 → `credit_url`，图源名 → `source_url` | 违反 Unsplash API Guidelines，会被吊销 key |
| 2 | **不要下载转存**：图片只按 `url` 直接加载，**不要**缓存到自己的 CDN/OSS 再复用 | Unsplash 硬性要求 hotlink（转存即违规） |
| 3 | **`onError` 切 `fallback`**：加载失败立刻画渐变块 | Unsplash CDN 在部分网络下取不到，会白屏 |

> 内存缓存（本次会话内复用解码后的位图）是允许的，**持久化到磁盘/自建 CDN 不允许**。

### React Native

```jsx
function Cover({ image }) {
  const [failed, setFailed] = useState(false);
  const showPhoto = image.type === 'photo' && !failed;

  if (!showPhoto) {
    // photo 取不到 / 本身就是 gradient → 都走渐变块
    const g = image.type === 'photo' ? image.fallback : image;
    return (
      <LinearGradient colors={[g.from, g.to]} style={cover}>
        <Text style={label}>{g.label}</Text>
      </LinearGradient>
    );
  }
  return (
    <View>
      <Image source={{ uri: image.url }} style={cover} onError={() => setFailed(true)} />
      {/* 署名：作者名与图源名各自可点 */}
      <Text style={credit}>
        Photo by{' '}
        <Text style={link} onPress={() => Linking.openURL(image.credit_url)}>
          {image.author}
        </Text>
        {' on '}
        <Text style={link} onPress={() => Linking.openURL(image.source_url)}>
          {image.source}
        </Text>
      </Text>
    </View>
  );
}
```

### SwiftUI

```swift
struct CoverView: View {
    let image: CoverImage          // 按上面 JSON 解码
    @State private var failed = false

    var body: some View {
        if image.type == "photo", !failed {
            ZStack(alignment: .bottomTrailing) {
                AsyncImage(url: URL(string: image.url)) { phase in
                    if case .failure = phase {
                        Color.clear.onAppear { failed = true }   // 失败切兜底
                    } else if let img = phase.image {
                        img.resizable().scaledToFill()
                    }
                }
                // 署名：Photo by <作者> on <图源>，两处各自可点
                HStack(spacing: 0) {
                    Text("Photo by ")
                    Link(image.author, destination: image.creditURL).underline()
                    Text(" on ")
                    Link(image.source, destination: image.sourceURL).underline()
                }
                .font(.caption2).foregroundStyle(.white)
                .padding(6).background(.black.opacity(0.35))
            }
        } else {
            let g = image.fallback ?? image
            LinearGradient(colors: [Color(hsl: g.from), Color(hsl: g.to)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
                .overlay(Text(g.label).font(.caption))
        }
    }
}
```

### 验收清单

- [ ] 每张图上都能看到「Photo by 作者名 on Unsplash」，两个词都是下划线链接
- [ ] 点作者名 → 摄影师主页；点 `Unsplash` → 图片详情页；两个 URL 都带 utm
- [ ] 断网 / 代理到不可达网络时，封面自动变渐变块，不白屏
- [ ] 没有把 `image.url` 下载后上传到自己的对象存储
- [ ] 列表页与详情页用的是**同一个** `image` 对象（署名不会在一处丢失）

> 原生端可用 `expo-linear-gradient` / iOS `CAGradientLayer` 实现同样的渐变。

---

## 六、版本详情 + 逐词时间轴

### `GET /data/versions/{version_id}.json`

**列表字段 + 以下**：

```json
{
  "paragraphs": [
    "Wikipedia said this on Monday.",
    "OpenAI agents tried to hack a note-taking tool."
  ],
  "body": "Wikipedia said this on Monday.\n\nOpenAI agents tried to hack...",

  "text": "Wikipedia said this on Monday. OpenAI agents tried to hack a note-taking tool. ...",
  "timeline": [
    { "i": 0, "w": "Wikipedia", "s": 0.1,"e": 0.3,  "sm": 100,  "em": 300,  "cs": 0,  "ce": 10, "si": 0 },
    { "i": 1, "w": "said",     "s": 0.31,"e": 0.52, "sm": 312, "em": 520,  "cs": 11, "ce": 15, "si": 0 },
    { "i": 2, "w": "this",     "s": 0.53,"e": 0.7,  "sm": 530, "em": 700,  "cs": 16, "ce": 20, "si": 0 }
  ],

  "vocab": [
    { "word": "agents", "pos": "noun", "zh": "智能体（AI 代理程序）", "note": "指能自主执行任务的 AI 程序" }
  ]
}
```

> 详情里**没有** `title_original` / `body_original`。抓来的原文（2026-10-27 起是中文报道）
> 只留在服务端数据库做审计，不随 CDN 公开。App 侧本来也没读这三个字段。

### 三个文本字段的区别

| 字段 | 内容 | 用途 |
|---|---|---|
| **`text`** | 段落换行**已压成空格**的单行文本 | **逐词高亮必须用它** |
| `body` | 保留 `\n\n` 段落分隔 | 分段展示 |
| `paragraphs[]` | 段落数组 | 分段渲染（**推荐**） |

### `timeline[]` 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `i` | int | 词序号（0 起） |
| `w` | string | 词文本（**含标点**，如 `rainforest,`） |
| `s` / `e` | float | 起止时间（秒，3 位小数） |
| `sm` / `em` | int | 起止时间（**毫秒，播放器直接用**） |
| `cs` / `ce` | int | 在 `text` 中的字符区间 `[cs, ce)` |
| `si` | int | 所属句子序号（按标点分段） |

**保证**：`sm` 严格单调递增、`cs` 严格递增不重叠、100% 覆盖全文（不含空格）。

---

## 七、高亮实现

```javascript
function activeIndex(tl, t) {          // t = 当前播放毫秒
  let lo = 0, hi = tl.length - 1, ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (tl[mid].sm <= t) { ans = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  return ans;
}

function render(detail, t) {
  const w = detail.timeline[activeIndex(detail.timeline, t)];
  if (!w) return;
  range.setStart(w.cs, w.ce);          // 在 detail.text 上标 range
}

// 倍速播放：sm/em 同比例缩放，无需重新请求
// 点词跳转：player.currentTime = w.sm / 1000
```

---

## 八、等级体系

| lang | level | code | label | 目标词数 |
|---|---|---|---|---|
| `en` | 1 | `en_a1` | A1 入门 | 110 |
| `en` | 2 | `en_a2` | A2 初级 | 150 |
| `en` | 3 | `en_b1` | B1 中级 | 200 |
| `en` | 4 | `en_b2` | B2 中高级 | 250 |
| `en` | 5 | `en_c1` | C1 高级 | 300 |
| `ja` | 1 | `ja_n5` | N5 初級 | 120 |
| `ja` | 2 | `ja_n4` | N4 初級 | 160 |
| `ja` | 3 | `ja_n3` | N3 中級 | 220 |
| `ja` | 4 | `ja_n2` | N2 中上級 | 280 |
| `ja` | 5 | `ja_n1` | N1 上級 | 340 |

用 `/data/index.json` 的 `levels` 驱动 UI。

---

## 九、音频

| 项 | 值 |
|---|---|
| 路径 | `/audio/{article_id}/{level_code}.mp3` |
| 格式 | MP3，Kokoro OSS，48kbps mono |
| `audio.engine` | `kokoro` |
| 音色（英） | `af_heart` |
| 音色（日） | `jf_alpha` |
| 可选音色（英） | `af_bella` / `am_michael` / `bf_emma` / `bm_george`（见 `audio.alternates`，v2.9） |
| 可选音色路径 | `/audio/{article_id}/{level_code}_{voice}.mp3` |
| 实测时长 | en_a1 74s / en_b2 128s / en_c1 165s / ja_n5 98s / ja_n1 355s |
| Range 请求 | ✅ 支持（可拖动进度条） |

内容不可变 → **URL 可永久缓存到本地**。

---

## 十、完整流程

> 📌 **v2.1 改动**：全部路径已同步为新 Base URL

```
App 启动
 ├─ GET /index.json             首页 + 等级字典（SHA 固定）
 │
 ├─ 首页（list）
 │    └─ 用 index.latest.versions.en / .ja 渲染
 │       每条自带 image / audio.url / detail_url
 │
 └─ 点进详情
      ├─ GET detail_url                 正文 + 词汇表 + 时间轴
      ├─ 播放 audio.url                 CDN 直出
      └─ 切等级 → GET /data/{date}/index.json，按 article_id 取另一等级
```

首次需拉 2 个文件（索引 + 首个详情），之后详情进内存缓存。

---

## 十一、内容更新

| 项 | 值 |
|---|---|
| 更新频率 | 每天一次（北京时间 05:00） |
| 每篇产出 | 10 个版本（5 英 + 5 日），各带音频与时间轴 |
| 保留天数 | **14 天**（音频约 30MB/天） |
| 超出保留 | 旧 `version_id` 的详情与音频被删除，索引移除 |

> App 若需永久保存某篇，请在本地持久化 `paragraphs` + `timeline` + 音频文件。

---

## 十二、错误处理

| 情况 | 表现 | 处理 |
|---|---|---|
| 内容未生成 | 404 | 显示「今日内容准备中」，稍后重试 |
| CDN 缓存旧版 | 索引缺今日 | 加 `?t=${Date.now()}` 重试 |
| `version_id` 不存在 | 404 | 版本可能已被清理（保留 14 天） |
| 网络超时 | — | 读本地缓存，兜底上次内容 |

---

## 十三、一份真实响应

`GET /index.json` 里的一个列表项（实际数据）：

```json
{
  "version_id": 71,
  "article_id": 8,
  "level_code": "en_a1",
  "lang": "en",
  "level": 1,
  "level_label": "A1 入门",
  "title": "Oil Companies Ask Supreme Court to Stop Climate Lawsuits",
  "title_zh": "石油公司求最高法院叫停气候诉讼",
  "lead": "Oil companies want the US Supreme Court to stop many climate lawsuits. They say federal law blocks these cases. Cities and counties want money for climate damage.",
  "lead_zh": "石油公司希望美国最高法院叫停许多气候诉讼。他们说联邦法律可以阻止这些案件。一些城市和县想要钱来应对气候损害。",
  "topic": "tech",
  "source": "arstechnica",
  "source_url": "https://arstechnica.com/tech-policy/2026/10/big-oil-asks-supreme-court-to-kill-climate-lawsuits-before-trial/",
  "image": {
    "type": "photo",
    "url": "https://images.unsplash.com/photo-1?ixid=XYZ&w=1600&q=75&fm=jpg&fit=max",
    "provider": "unsplash",
    "credit": "Photo by Annie Spratt on Unsplash",
    "author": "Annie Spratt",
    "credit_url": "https://unsplash.com/@anniespratt?utm_source=daily-english-news&utm_medium=referral",
    "source": "Unsplash",
    "source_url": "https://unsplash.com/photos/abc123?utm_source=daily-english-news&utm_medium=referral",
    "fallback": { "type": "gradient", "from": "hsl(285, 42%, 62%)", "to": "hsl(323, 46%, 48%)", "label": "TECH" }
  },
  "published_date": "2026-10-06",
  "word_count": 129,
  "reading_minutes": 0.6,
  "preview": "On Monday, the US Supreme Court heard a case about climate lawsuits. Oil companies ExxonMobil and Suncor are in the case. The city of Boulde",
  "preview_zh": "周一，美国最高法院审理了一个关于气候诉讼的案件。石油公司埃克森美孚和森科能源是案件当事方。科罗拉多州博尔德市在2018年起诉了它们。博尔德说这些公司就气候变化对公众撒谎。博尔德想要钱来弥补极端天气造成的损失。",
  "has_audio": true,
  "audio": {
    "id": 63,
    "url": "https://pub-aba43a6fb1db4dc08fede1dbc81f3241.r2.dev/audio/8/en_a1.mp3",
    "duration": 54.925,
    "size_bytes": 333216,
    "engine": "kokoro",
    "voice": "af_heart",
    "word_count": 149,
    "has_timeline": true
  },
  "detail_url": "https://cdn.jsdelivr.net/gh/chjam12301-sys/news-etl@e302484/content/data/versions/71.json"
}
```

`latest.versions.ja[2]` 的中日对照：

| 字段 | 内容 |
|---|---|
| `title` | 石油大手、気候訴訟を止めたい——最高裁で弁論 |
| `title_zh` | 石油巨头想让气候诉讼停下来，最高法院开庭辩论 |



---

## 十四、接入自检清单

> 📌 **v2.1 新增**：首条检查项 —— Base URL 的 SHA 须运行时获取

- [ ] Base URL 的 SHA 来自 GitHub API（不是写死、也不是 `@main`）
- [ ] `index.version.published_at` 是最新发布时间（不是几天前）
- [ ] `index.latest.versions.en.length === 5`
- [ ] `item.image.type` 有 `photo` / `gradient` **两个分支都能正常渲染**
- [ ] `detail.paragraphs_zh.length === detail.paragraphs.length`（或中译为空时不崩溃）
- [ ] 用 `has_translation` 决定是否渲染译文区，而不是只看字段是否为空
- [ ] `audio.url` 能播放，且 `duration` 与实际时长一致
- [ ] `detail.timeline.length === item.audio.word_count`
- [ ] `detail.text.slice(w.cs, w.ce) === w.w`（至少验 20 个词，全部相等）
- [ ] 播放时高亮不跳字

第 4 条不过就是误用了 `body`。
