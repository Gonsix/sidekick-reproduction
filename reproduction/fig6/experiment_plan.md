# Sidekick Figure 6 再現実験計画書

## 1. 実験の目的と位置づけ
USENIX NSDI '24 論文 *Sidekick: In-Network Assistance for Secure End-to-End Transport Protocols* (Yuan et al.) の **Figure 6**（近側区間のランダム損失率 0〜8% に対する 10 MB アップロード goodput の比較）を、我々の独立実装（`/home/gonsix/sidekick_reproduction/quiche`）の徹底監査・改修を経たうえで、著者と一致させた **Mininet + `tc` (`grenville`)** 環境で実測・再現する。

## 2. 事前コード監査で特定した課題と改修内容（Step 1）
実験に先立ち独立実装を精査し、以下の 4 点を改修してビルド・単体テストを行う。
1. **CUBIC small-loss rollback の明示制御（Fix A）**: `Config::enable_cubic_rollback(bool)`（既定 `true`）と CLI オプション `--cubic-rollback on|off` を追加し、メイン実験では著者公開 `quiche` fork と整合する rollback OFF を明示適用、感度実験で ON を比較可能にする。`audit_cubic_rollbacks()` を標準出力 JSON に記録する。
2. **PACUBIC の近側回復期間・RTT 比・`alpha_aimd` の整合（Fix B）**:
   - 従来は近側パケットの送信時刻に基づく E2E RTT ベースの `in_congestion_recovery` 判定により、E2E ACK 到着の 1 RTT 分だけ輻輳ウィンドウ成長が抑制される問題があった。近側損失発生時のみ `sidekick_near_recovery_end = now + near_rtt` により近側 RTT 分の回復期間とし、通常 E2E 損失時は従来どおり E2E 回復期間を用いる。
   - `r = near_rtt / min_rtt` で最小伝搬 RTT 比率を算出・維持し、`congestion_event` 時の `alpha_aimd = 3(1-β)/(1+β)` も経路適応 `β` に合わせる。
3. **高損失域に耐える無制限 Generation Reset と `SKA1` 確認（Fix C）**:
   - `sidekick_support/mod.rs` の `resets < 3` 上限を撤廃し、高損失域（5〜8%）で `m > t=10` が繰り返されても `reset_sidekick()` が継続動作するようにする。また `SKA1` 応答で `acked_generation` を追跡し、`SKC1` 損失時も 20 ms 後に安全に新 generation へ再同期する。
4. **Pacing ループの応答性改善と診断指標出力（Fix D）**:
   - `sidekick_transfer.rs` の送信ループで `info.at` まで待機して 1 パケット送信したらループを抜け、即座に受信・quACK 処理を回す。出力 JSON に `audit_heuristic_rollbacks`, `near_rtt_ms`, `min_rtt_ms` を追加する。

## 3. ネットワークトポロジとキュー設定（著者 `mininet/network.py` 準拠）
Gonsix Ubuntu 上の特権 Docker コンテナ `sidekick-independent` 内で `Mininet(controller=None, link=TCLink)` を用いて 3 ノード直線トポロジを構築する。

```text
Sender (h2)              Proxy / Router (r1)              Receiver (h1)
10.0.2.10/24  <------->  r1-eth1: 10.0.2.1/24
(h2-eth0)     Link 1     r1-eth0: 10.0.1.1/24  <------->  10.0.1.10/24 (h1-eth0)
              (近側区間)                        Link 2     (遠側区間)
```

| 論文上の呼称 | 著者コード上の引数 | 区間 | 片道遅延 | 帯域 | ランダム損失率（両方向インターフェース） |
|---|---|---|---:|---:|---|
| **Link 1（近側）** | `delay2`, `bw2`, `loss2` | `h2-eth0` ↔ `r1-eth1` | 1 ms | 100 Mbit/s | 0%〜8% を掃引 |
| **Link 2（遠側）** | `delay1`, `bw1`, `loss1` | `r1-eth0` ↔ `h1-eth0` | 25 ms | 10 Mbit/s | 0% 固定 |

- **E2E 最小 RTT**: `2 × (1 + 25) = 52 ms`、**近側最小 RTT**: `2 ms`
- **ボトルネック帯域 BDP**: `52 ms × 10 Mbit/s = 65,000 bytes`
- **キュー規律 (`grenville`)**: 全 4 インターフェース（`h1-eth0`, `r1-eth0`, `r1-eth1`, `h2-eth0`）に以下を適用
  - `netem loss <loss>% delay <delay>ms` → `htb default 10` (`rate <bw>Mbit`) → `red limit 260000 (4×BDP) avpkt 1000 adaptive harddrop bandwidth <bw>Mbit`
- **TSO/GSO**: 著者 `mininet/main.py` の既定値（`tso on gso on`）に合わせ、`ethtool -k` を記録する。

## 4. 比較プロトコルと実験規模
全条件で **10,000,000 bytes (10 MB = 80 Mbit)** を転送し、`goodput_mbps = 80.0 / elapsed_s` を算出する（著者スクリプトの `head -c 10M` = 10 MiB との約 4.63% 単位差はレポートで明記）。
- `QUIC E2E`（9点: `0, 0.25, 0.5, 1, 1.5, 2, 3, 4, 5%` × 10試行 = 90試行）
- `QUIC+Sidekick`（17点: `0..8%` 0.5%刻み × 10試行 = 170試行、quACK `30 ms` / `t=10`）
- `TCP E2E`（12点: `0, 0.25, 0.5, 1, 1.5, 2, 3, 4, 5, 6, 7, 8%` × 10試行 = 120試行）
- `TCP+PEP`（17点: `0..8%` 0.5%刻み × 10試行 = 170試行、`pepsal` + `iptables TPROXY`）
- メイン合計 **550試行** ＋ CUBIC rollback ON 感度実験 **12試行**（`1%, 4%` × `quic, quack` × 3試行）。
