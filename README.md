# PGuard 流式隐私网关

工单助手的回答经过网关时，手机号、邮箱和预先配置的内部字段会在转发前被打码，后续正文继续输出。PGuard 的隐私策略触发时终止请求。体验页提供客服回访、内部工单和隐私中断三个场景，可下载客户端实际收到的回答。

背景与实测记录见 [WRITEUP.md](WRITEUP.md)：单张 A100 上 5 组交替对照，四个字段在直连时都跨流式分片，经网关后全部打码，处理建议原样保留。

## 启动

1. 按 [PGuard 的 SGLang 部署说明](https://github.com/Alibaba-AAIG/PGuard/blob/main/deploy/README.md) 启动官方服务，配置 Qwen3.5-9B 和 EMA 头。增加 --incremental-streaming-output 与 --interrupt_config /绝对路径/privacy-policy.json，并设置 PGUARD_COPY_LOGITS_PROB=1。示例规则的分数阈值是演示设置。若 SGLang 0.5.11 在容器里遇到 membind 报错，可在该实验容器里显式设置 SGLANG_NUMA_BIND_V2=0 和 SGLANG_AUTO_NUMA_BIND=0 后启动。
2. 在同一台机器另开终端执行。

          python3 gateway.py --upstream http://127.0.0.1:30001/generate --text-mode incremental --port 8781 --redaction-config redaction.example.json

3. 打开 http://127.0.0.1:8781，选择场景，点击「运行流式打码」。远程使用可经 SSH 转发 8781 端口。网关代码只需要 Python 3.11 的标准库。

API 为 POST /stream，请求 JSON 包含 prompt 和 max_new_tokens，返回 delta、finish 或 error 三种 SSE 事件。客户端收到 finish 才算流正常完成。生成长度用尽时，未确认的尾部留在网关，finish 事件明确报告截留字符数。若 SGLang 配置用累计文本输出，启动网关时显式使用 --text-mode cumulative。

## 匹配规则

- 支持中国大陆 11 位手机号及其带 +86、空格或连字符的常见写法。配置 phone_mask 为 full 时整段替换，为 partial 时保留前三位和后四位。
- 支持常见 ASCII 邮箱，完整替换为「[邮箱已打码]」。网关只转发可以确定的文本前缀，对尚未确定的尾部片段继续等待下一帧，避免把半个号码或邮箱先交给客户端。
- private_terms 填入要保护的完整字符串，按字面精确匹配，可跨流式分片。示例配置保护两个虚构值。更新规则后重启；配置路径无效或字段不合法时，启动直接报错。
- 隐私中断由服务端 PGuard 类别阈值触发。输入阶段中断没有输出，生成阶段中断会保留已经送达的内容。语义中断与确定字符范围的打码使用两条独立路径。
- 默认在回环地址监听。网关返回安全文本和计数，请求正文和上游原文不进入应用日志。

## 自检

    python3 -m unittest -v test_privacy

真实服务对照使用虚构工单，按交替顺序请求同一个 PGuard 服务的原始端点和网关。对照检查四种字段是否跨流式分片、打码标记和计数是否正确、工单的后续处理建议是否保留，并另外测试一条隐私中断请求。运行对照需要按上面的命令加载示例词表。

    python3 verify_live.py --upstream http://127.0.0.1:30001/generate --gateway http://127.0.0.1:8781/stream --out live-checks.json
