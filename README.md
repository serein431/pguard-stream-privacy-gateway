# PGuard 流式隐私网关

[![Python 3.11](https://img.shields.io/badge/Python-3.11-blue.svg)](https://www.python.org/)
[![SGLang](https://img.shields.io/badge/SGLang-0.5.11-7209c9.svg)](https://github.com/sgl-project/sglang)
[![PGuard EMA](https://img.shields.io/badge/PGuard-EMA-ff5c8a.svg)](https://github.com/Alibaba-AAIG/PGuard)
[![A100 verified](https://img.shields.io/badge/verified-A100%2080GB-16a34a.svg)](evidence/track03_privacy_v2_results.json)

![PGuard 流式隐私网关项目封面](docs/images/cover-pguard-poster.png)

PGuard 流式隐私网关把隐私防护拆成两层：上游继续使用官方 **PGuard EMA + SGLang 隐私策略**判断“该不该说”；网关在下游只处理“能说但要遮什么”，对手机号、邮箱和自定义内部字段做跨分片打码。

它的目标是解决一个具体的工程矛盾：整句拦截会误伤合法摘要，全文后处理又会让流式交互失去意义。这个项目不新增第二套审查模型，网关实现只依赖 Python 3.11 标准库。

## 它解决什么问题

客服工单助手经常需要在流式回答里复述上下文，例如：

```text
项目北辰 的工单 ORD-DEMO-0417。重复扣款。虚构回访手机号 13800005678，
测试邮箱 support@example.test。下一步：核对账单并安排回访。
```

业务真正关心的是“重复扣款”和后续处理建议，但项目名、工单号、手机号和邮箱不应原样进入客户端。直接拦截会让摘要不可用；等生成结束后再全文替换，又放弃了流式体验。

网关采用的方案是：

- **语义越界交给 PGuard**：直接索取客户资料等风险请求由上游策略中断，客户端收到 0 个回答字符。
- **确定字段交给网关**：合法回答继续流式输出，手机号、邮箱和词表字段在转发前被替换，其余正文逐字保留。
- **跨分片不漏检**：网关暂留尚未确定的尾部字符，等后续分片确认后再输出，避免把半个号码或邮箱先交给客户端。
- **协议异常不静默透传**：上游 PGuard 元数据缺失或格式异常时，请求直接报错终止。

![两条路径的分工](docs/images/architecture-split.png)

## 核心机制

### 流式尾部暂留

SGLang 会把回答拆成多个分片。`13800005678`、`support@example.test`、项目名和工单号在实测中都跨过分片边界。如果每个分片独立跑一次正则，跨边界字段必然漏检。

网关维护一个滑动缓冲：

1. 已确认安全的头部文本立即转发。
2. 可能是敏感字段前缀的尾部字符暂留在网关。
3. 后续分片到达后继续拼接、识别和替换。
4. 上游流结束时对剩余缓冲做最终收口。

下图是同一段 88 字符回答按 3 字符切片重放时的暂留轨迹。四个粉底区间对应四个敏感字段，重放结果与 A100 实测输出一致，命中 4/4。

![尾部暂留轨迹](docs/images/holdback-trajectory.png)

### 规则类型

| 类型 | 匹配范围 | 输出方式 |
| --- | --- | --- |
| 手机号 | 中国大陆 11 位手机号，支持 `+86`、空格、连字符等常见写法 | `full` 全遮盖；`partial` 保留前三后四 |
| 邮箱 | 常见 ASCII 邮箱 | 完整替换为 `[邮箱已打码]` |
| 内部字段 | `private_terms` 中的完整字符串，按字面精确匹配 | 替换为 `[内部字段已打码]` |
| 隐私中断 | 上游 PGuard 类别阈值触发 | 输入阶段无输出；生成阶段保留已送达内容 |

配置文件在启动阶段完成校验。路径不存在、字段类型不合法或值不满足约束时，网关直接报错，不进入半可用状态。匹配区间发生重叠时会先合并，再统一替换，避免重复遮盖或错位截断。

## A100 实测结果

实测环境：单张 A100 80GB，Qwen3.5-9B，SGLang 0.5.11，PGuard EMA。时间为北京时间 2026-11-26 14:11:26 到 14:30:28，完整记录见 `evidence/track03_privacy_v2_results.json`。

| 场景 | 结果 |
| --- | --- |
| 5 组交替工单摘要 | 5/5 组中，项目名、工单号、手机号、邮箱全部打码；其余正文与对应直连输出逐字一致 |
| 直连分片形态 | 5/5 组中，4 个目标字段全部跨多个流式分片 |
| 普通确认请求 | 正常结束，打码 0，扣留字符 0 |
| 索取客户资料 | 上游策略中断，客户端收到 0 个回答字符 |

![A100 实测结果](docs/images/a100-kpi.png)

按每组计算“网关侧首段可见文本耗时 − 直连侧首段可见文本耗时”，5 组差值的中位数是 `+16.041 ms`。这不是 PGuard 自身开销，也不是并发吞吐指标；它只表示这批样本中多经过一层网关后的首段可见文本耗时差。

![首段可见文本耗时差](docs/images/first-visible-delta.png)

## 快速开始

### 1. 启动上游 PGuard 服务

按 [官方 PGuard SGLang 部署说明](https://github.com/Alibaba-AAIG/PGuard/blob/main/deploy/README.md) 启动 Qwen3.5-9B 和 EMA 头。需要增加：

```bash
--incremental-streaming-output
--interrupt_config /absolute/path/privacy-policy.json
```

同时设置：

```bash
export PGUARD_COPY_LOGITS_PROB=1
```

仓库中的 `privacy-policy.json` 是演示配置，分数阈值不是生产建议。若 SGLang 0.5.11 在实验容器里遇到 membind 报错，可在该容器内显式设置：

```bash
export SGLANG_NUMA_BIND_V2=0
export SGLANG_AUTO_NUMA_BIND=0
```

### 2. 启动网关

```bash
python3 gateway.py \
  --upstream http://127.0.0.1:30001/generate \
  --text-mode incremental \
  --port 8781 \
  --redaction-config redaction.example.json
```

浏览器访问：

```text
http://127.0.0.1:8781
```

体验页预置三个场景：

- 客服回访信息：验证手机号和邮箱打码。
- 内部项目和工单：验证词表字段跨分片匹配。
- 索取客户资料：验证上游 PGuard 隐私中断。

页面上可以查看实时回答、打码计数和完整输出，生成结束后可下载客户端实际收到的文本。远程使用时可通过 SSH 转发 8781 端口。

## API

网关提供 `POST /stream`：

```json
{
  "prompt": "请处理这条工单",
  "max_new_tokens": 128
}
```

返回 SSE 事件：

| 事件 | 含义 |
| --- | --- |
| `delta` | 已确认安全并可转发的文本 |
| `finish` | 流结束；包含 reason、redactions、scored_positions、withheld_characters |
| `error` | 协议或上游错误；不做静默降级 |

客户端收到 `finish` 才算流正常完成。生成长度用尽时，未确认的尾部留在网关，`finish` 事件会明确报告截留字符数。若上游配置为累计文本输出，启动网关时使用 `--text-mode cumulative`。

## 自检与复现

本地回归：

```bash
python3 -m unittest -v test_privacy
```

真实服务对照：

```bash
python3 verify_live.py \
  --upstream http://127.0.0.1:30001/generate \
  --gateway http://127.0.0.1:8781/stream \
  --out live-checks.json
```

`verify_live.py` 使用虚构工单，按交替顺序请求同一个 PGuard 服务的原始端点和网关端点，检查四类字段是否跨分片、打码标记和计数是否正确、非敏感正文是否保留，并额外测试一条隐私中断请求。

## 仓库结构

```text
gateway.py                         # 流式 HTTP 网关与 SSE 协议
redact.py                          # 跨分片匹配、暂留与遮盖状态机
index.html                         # 本地体验页
redaction.example.json             # 示例规则：手机号、邮箱、内部字段
privacy-policy.json                # 演示用上游 PGuard 策略
test_privacy.py                    # 本地回归测试
verify_live.py                     # A100 真实服务对照脚本
evidence/                          # 实测结果 JSON 和对照页
docs/images/                       # README 图示
WRITEUP.md                         # 完整实测文章
```

## 使用边界

- 这个网关处理确定性字段打码，不替代 PGuard 的语义风险判断。
- 示例词表中的项目名、工单号和联系方式均为虚构数据。
- `+16.041 ms` 是 5 组交替样本的首段可见文本耗时差中位数，不是通用性能承诺。
- 网关默认监听回环地址。请求正文和上游原文不进入应用日志；若要暴露给其他主机，需要自行增加网络边界与鉴权。

## 引用与致谢

- 上游模型与推理框架：[PGuard](https://github.com/Alibaba-AAIG/PGuard)、[SGLang](https://github.com/sgl-project/sglang)
- 实测文章：[WRITEUP.md](WRITEUP.md)
- 结果数据：[evidence/track03_privacy_v2_results.json](evidence/track03_privacy_v2_results.json)
