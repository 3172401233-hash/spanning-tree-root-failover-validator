# spanning-tree-root-failover-validator

验证 STP 根桥切换、端口角色和临时环路：纯内存的 802.1D 风格状态机 +
收敛规划器，Python 3.8.2 兼容，仅依赖标准库。

## 重要说明：不发送真实 BPDU

本项目**不会发送任何真实 BPDU**。所有 BPDU 交换都发生在进程内的
`stp.network.Network` 对象里：不创建套接字、不触碰网卡、不进入任何
网络命名空间。它是一个离线仿真与验证工具，用于推演根桥故障后的
收敛行为，而不是一个运行在真实链路上的 STP 守护进程。

## 组成

- `stp/model.py` — 桥 ID（优先级 + MAC，字典序 tie break）、BPDU
  （含 `epoch`/`seq`/`message_age`）、端口角色与状态枚举。
- `stp/bridge.py` — 单桥状态机。按时间片（`tick()`）计算根桥、根端口
  与阻塞端口；处理 BPDU 接收、链路故障/恢复、拓扑变更通知（TCN）
  和进程重启事件；旧 BPDU 通过 `(epoch, seq)` 与 `message_age` 识别
  并丢弃，证据记录在 `stale_bpdus`。
- `stp/network.py` — 多桥仿真器。按时间片投递 BPDU（支持逐链路时延
  模拟晚到 BPDU），检测转发环路（`loop_evidence`）与双根区间
  （`dual_root_intervals`），并生成每个时间片的拓扑快照。
- `stp/planner.py` — 收敛规划器。读取持久化快照，输出最终转发端口、
  环路证据、双根区间和安全恢复顺序（先阻塞冗余端口 → 按到根距离
  启用根端口 → 启用指定端口），`verify_plan()` 校验计划的每一步
  都不构成环路。
- `stp/persistence.py` — 快照/运行记录的 JSON 持久化。

## 运行

```sh
python -m unittest          # 运行全部测试
python -m stp snapshot.json # 演示：根桥故障 → 切换 → 恢复，并写出快照
```

演示输出包括：各阶段根桥归属、最终转发端口、临时环路证据、双根
区间，以及规划器给出的安全恢复顺序。

## 测试覆盖（tests/test_stp.py）

- 初始收敛与唯一根桥、桥 ID tie break（同优先级比 MAC、等开销比发送者）
- 根桥故障后的切换（B/C/D 重新选举次优根）
- 旧 BPDU 晚到 / 过期 BPDU 被拒绝，不反向改变根桥归属
- 进程重启（epoch 递增，重启后重新收敛）
- 临时环路被检测并最终消除、双根区间被记录
- 多次拓扑变化（链路断开/恢复 + 重启交替）后仍收敛且无环
- 规划器恢复顺序的形状、安全性校验与持久化往返
