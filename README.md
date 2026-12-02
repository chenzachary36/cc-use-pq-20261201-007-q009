# 实训网关策略与通讯证据

校区网安值班员按明确的实训网段、服务地址、DNS 主机名、TLS 证书公钥指纹和课期准备放行策略。每台网关有独立的策略代际和收录序号。控制端分开显示已安排、已应用、已拒绝和已关闭的策略。上传顺序有缺口时可在网关侧保留待交接材料，直到收到对端签发的收录证明。

工具在隔离环境中处理本地通讯元数据和已核验的证据。网关端提供参考裁决，实际部署由可信采集或执行组件传递来源地址、目的地址、端口、主机名、TLS 验证结果和公钥指纹。参考裁决不打开网络连接，也不替代真实网关的报文过滤和 TLS 校验。示例使用文档地址和虚构域名。

## 安装与验证

使用 Python 3.11 或以上版本和 SQLite 3.37 或以上版本。程序使用标准库。从项目根目录运行。

```sh
python3 -m campusguard --help
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q campusguard
PYTHONPATH=. python3 -B tests/acceptance.py
```

最后一条在临时目录通过真实的控制端、网关端和文件交接命令完成一次策略发布，收录网关证据并检查发现的偏差。

## 现场运行

数据文件和交换目录须由操作系统权限保护。用 `new-key` 为各个网关生成独立密钥，密钥由两端分别安全保管，交换目录只放普通报文文件。HMAC 用于鉴别报文内容和通讯方向，报文仍需要存放于受限目录。网关和控制端是该密钥的信任范围。目录复核记录包含操作人的说明，直接调用本地命令的权限由操作系统控制。

```sh
mkdir -p local/keys local/exchange
python3 -m campusguard control --db local/control.sqlite init
python3 -m campusguard gateway --db local/north.sqlite init
python3 -m campusguard new-key local/keys/north-edge.secret
python3 -m campusguard new-key local/keys/south-edge.secret
python3 -m campusguard control --db local/control.sqlite catalog-import --keys local/keys --input fixtures/training.json
python3 -m campusguard gateway --db local/north.sqlite enroll north-edge --key local/keys/north-edge.secret
```

1. `control draft` 接受 `release`、`note`、`targets`、`from`、`until` 和 `grants`。许可含 `segment`、`endpoint`、`from` 和 `until`。时间为 UTC Unix 秒，含起点，到终点即失效。策略最长七天，空许可清单表示默认全部拒绝。目录中端点的地址、端口和指纹列表是明确允许集合。
2. `preview` 返回与当前确认策略相比增加、减少和变更的许可，`probe` 可用 `at` 和 `flow` 的数组比对具体通讯。每个网关先用 `review` 取得待复核摘要，再用 `approve` 导入 `release`、`gateway`、`approval_digest`、`reviewer` 和 `rationale`。父策略或目录发生变化时重新检查，不沿用过期复核。下发前可收回复核。
3. `schedule` 为已复核策略安排下发。如果指定多个网关，同一次排程整体成功或回退。每台网关同一时刻允许一项未确认交付。用 `exchange send-plan` 导出，用 `exchange take-plan` 收取。新代际在网关应用时立即接替父策略，尚未到新策略起点时会拒绝通讯。签收失败或超期拒绝不改变已应用代际。
4. 在网关用 `sample` 批量裁决带 `source`、`address`、`port`、`host`、`transport`、`tls_verified` 和 `pin` 的本地通讯元数据。实际执行组件可用 `record` 提供 `flow` 和 `actual` 对象。策略拒绝未知网段、非 TLS 通讯、未核验握手和证书指纹不符的会话。用 `hold` 暂停本地放行，下一次成功应用新代际后恢复。
5. 用 `exchange send-reports`、`take-reports`、`take-confirmation` 交付报文。报文按连续序号正常收录，相同签名报文重送得到相同的收录凭证。控制端如已收录但尚未写出回执文件，只需重新交付原转包。每个文件名绑定网关和序号范围，已有不同内容不覆盖。也可用 `gateway outbox`、`control upload`、`gateway confirm` 直接交接 JSON。收录凭证逐项标明 `basis`：`online` 为在线收录，`sealed` 为依据已封存原收录承诺的确认。
6. 接管人员可查 `delivery-chain`、`fleet`、`coverage`、`arrivals` 和 `triage`。正处置中的异常会按优先级显示。查到异常后可登记复核及关闭，关闭记录不清除网关策略差异。覆盖统计来自已确认策略和时间窗，通讯证据是否完整应另查收录进度。

## 存档与状态核对

`control backup --output <存档路径>` 生成一致性副本，`control --db <存档路径> inspect-archive` 验证引用、策略摘要和收录边界，已有文件不会被覆盖。控制端可用 `checkup-request` 请求网关给出独立的短时状态证明，网关用 `checkup-reply` 回传，控制端通过 `checkup-verify` 比较网关实际已见代际、本地已确认上传和收录流水。状态证明只提供诊断，不补造正常策略签收或通讯证据。存档用于调查和比对。

## 到期封存与跨段核验

审计月结束后，通讯资料的最小化封存按**独立网关**办理，不影响其他网关，也不改变转运包的文件名、序号范围和重试约定。

1. `control seal-plan <gateway>` 预演一次封存：列出本批可最小化的无异常收录、因开放例外必须保留全文的邻近序号（`held_back`），以及仍在线的收录区间。存在开放例外（`finding.state=open`）的报文不会被封存，例外与原文的关联不会因到期时刻而丢失。
2. `control seal --input <封存请求>` 执行封存，请求含 `gateway`、`operator` 和可选 `limit`。每条收录只保留序号、报文类型、收录指纹、策略代际和封存状态；每批封存生成 `seal_id`、连续序号边界、代际清单、封存时保留区间和对全部条目的承诺摘要（commitment），并写入操作流水。封存不删除收录行、不改变 `stream_head`，因此序号连续性和后续缺口校验保持有效。
3. `control seal-verify <gateway> <seal_id>` 重新计算承诺并比对本地最小化条目，返回该批指向的真实策略代际与发布编号、封存时保留的邻近区间，以及其中哪些例外仍在调查、哪些已由后续办理释放。`control retention <gateway>` 汇总该网关全部已封存区间、仍在线区间和需要另行取证的区间。
4. 网关在控制端已收录但尚未收到确认时遇到封存，重发旧批次仍按原指纹得到确认：相同签名内容返回同一封存凭证；相同序号的不同内容仍报 `sequence_conflict`，不会被当作已收录。凭证每项带 `basis`（`online` 或 `sealed`）和封存批次的 `seal_id`；封存重放只返回最小属性，不携带裁决详情、源网段或通讯属性，也不会再次生成异常。
5. 一个月末转运包横跨已封存与仍在线区间时，网关 `confirm` 逐序号核对：凭证缺口报 `confirmation_gap`，指纹与本地 outbox 或封存台账不符报 `confirmation_mismatch`，不会因为凭证里出现较大的已收序号就清空整包。按封存承诺确认的序号写入网关本地 `sealed_ledger`，可用 `gateway sealed-ledger` 按序号核对哪些是在线确认、哪些依据已封存的原收录承诺确认。开放例外对应的报文始终保留在 outbox 直至其例外关闭、下一批封存办理。
6. 案件关闭后，再次 `seal` 即可封存被释放的保留条目；`seal-verify` 用最少必要证据说明该段是否完整。封存批次纳入 `backup`/`inspect-archive` 的一致性检查，承诺被篡改或封存条目缺少对应批次时存档校验失败。
