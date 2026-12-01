#!/usr/bin/env python3
"""Author-matched Mininet Figure 6 runner for the independent Sidekick implementation."""
import argparse
import hashlib
import json
import os
import pathlib
import random
import re
import secrets
import signal
import subprocess
import sys
import time
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.net import Mininet

os.environ.setdefault("SHELL", "/bin/bash")

ROOT = pathlib.Path("/work/quiche")
BIN = ROOT / "target/release/examples"
EXP_DIR = pathlib.Path("/work/fig6_experiment")
PAYLOAD_PATH = EXP_DIR / "payload_10MB.bin"
PAYLOAD_BYTES = 10_000_000

TARGET_LOSSES = {
    "quack": [x * 0.5 for x in range(0, 17)],
    "pep": [x * 0.5 for x in range(0, 17)],
    "quic": [0.0, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0],
    "tcp": [0.0, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0],
}


def ensure_payload():
    if not PAYLOAD_PATH.exists() or PAYLOAD_PATH.stat().st_size != PAYLOAD_BYTES:
        rng = random.Random(20261125)
        PAYLOAD_PATH.write_bytes(rng.randbytes(PAYLOAD_BYTES))
    return hashlib.sha256(PAYLOAD_PATH.read_bytes()).hexdigest()


def cmd_out(argv, cwd=None):
    return subprocess.run(
        [str(x) for x in argv],
        check=True,
        text=True,
        capture_output=True,
        cwd=cwd,
    ).stdout


def must(host, cmd, timeout=30):
    p = host.popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate(timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(
            f"host command failed ({p.returncode}): {cmd}\nstdout={out.decode(errors='replace')}\nstderr={err.decode(errors='replace')}"
        )
    return out.decode(errors="replace")


def save_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def append_jsonl(path, row):
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def parse_single_json(text, label):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and "role" in obj:
                rows.append(obj)
        except json.JSONDecodeError:
            pass
    if len(rows) != 1:
        raise RuntimeError(f"expected 1 JSON line for {label}, got {len(rows)}:\n{text[-1000:]}")
    return rows[0]


def parse_tc_drops(tc_text):
    drops = {}
    cur = None
    for line in tc_text.splitlines():
        m = re.match(r"qdisc\s+(\S+)\s+(\S+):", line)
        if m:
            cur = f"{m.group(1)}_{m.group(2)}"
        m2 = re.search(r"dropped\s+(\d+)", line)
        if m2 and cur:
            drops[cur] = drops.get(cur, 0) + int(m2.group(1))
    return drops


class Fig6Network:
    def __init__(self, loss2_pct):
        self.loss2_pct = loss2_pct
        self.net = None
        self.h1 = None
        self.r1 = None
        self.h2 = None

    def __enter__(self):
        self.net = Mininet(controller=None, link=TCLink)
        self.h1 = self.net.addHost("h1", ip="10.0.1.10/24", mac="00:00:00:00:00:01")
        self.h2 = self.net.addHost("h2", ip="10.0.2.10/24", mac="00:00:00:00:00:02")
        self.r1 = self.net.addHost("r1")
        self.net.addLink(self.r1, self.h1)
        self.net.addLink(self.r1, self.h2)
        self.net.build()

        must(self.r1, "ifconfig r1-eth0 0")
        must(self.r1, "ifconfig r1-eth1 0")
        must(self.r1, "ifconfig r1-eth0 hw ether 00:00:00:00:01:01")
        must(self.r1, "ifconfig r1-eth1 hw ether 00:00:00:00:01:02")
        must(self.r1, "ip addr add 10.0.1.1/24 brd + dev r1-eth0")
        must(self.r1, "ip addr add 10.0.2.1/24 brd + dev r1-eth1")
        must(self.r1, "sysctl -w net.ipv4.ip_forward=1")
        must(self.h1, "ip route add default via 10.0.1.1")
        must(self.h2, "ip route add default via 10.0.2.1")

        # Author network.py mapping: delay1/bw1/loss1 = far (h1<->r1), delay2/bw2/loss2 = near (r1<->h2)
        delay1, delay2 = 25, 1
        bw1, bw2 = 10, 100
        loss1 = 0
        bdp = int(2 * (delay1 + delay2) * min(bw1, bw2) * 1_000_000 / 1000 / 8)
        assert bdp == 65000
        for host, iface, loss, delay, bw in [
            (self.h1, "h1-eth0", loss1, delay1, bw1),
            (self.r1, "r1-eth0", loss1, delay1, bw1),
            (self.r1, "r1-eth1", self.loss2_pct, delay2, bw2),
            (self.h2, "h2-eth0", self.loss2_pct, delay2, bw2),
        ]:
            must(host, f"tc qdisc add dev {iface} root handle 2: netem loss {loss}% delay {delay}ms")
            must(host, f"tc qdisc add dev {iface} parent 2: handle 3: htb default 10")
            must(host, f"tc class add dev {iface} parent 3: classid 3:10 htb rate {bw}Mbit")
            must(host, f"tc qdisc add dev {iface} parent 3:10 handle 11: red limit {bdp*4} avpkt 1000 adaptive harddrop bandwidth {bw}Mbit")
        return self

    def snapshot_tc(self):
        return {
            "h1-eth0": must(self.h1, "tc -s qdisc show dev h1-eth0"),
            "r1-eth0": must(self.r1, "tc -s qdisc show dev r1-eth0"),
            "r1-eth1": must(self.r1, "tc -s qdisc show dev r1-eth1"),
            "h2-eth0": must(self.h2, "tc -s qdisc show dev h2-eth0"),
        }

    def __exit__(self, exc_type, exc, tb):
        if self.net is not None:
            try:
                self.net.stop()
            except Exception:
                pass
        subprocess.run(["mn", "-c"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def terminate_proc(p):
    if p is None:
        return
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=3)


def run_quic_trial(net, proto, loss_pct, trial_idx, cubic_rollback):
    token = secrets.token_hex(16)
    is_quack = proto == "quack"
    timeout_s = 480
    xfer_bin = str(BIN / "sidekick_transfer")
    proxy_bin = str(BIN / "sidekick_proxy")

    recv_proc = None
    proxy_proc = None
    send_proc = None
    try:
        recv_cmd = [
            xfer_bin,
            "--role", "receiver",
            "--bind", "10.0.1.10:4433",
            "--bytes", str(PAYLOAD_BYTES),
            "--timeout", str(timeout_s),
            "--ack-delay-ms", "0",
            "--cert", str(ROOT / "reproduction/cert.pem"),
            "--key", str(ROOT / "reproduction/key.pem"),
            "--cubic-rollback", cubic_rollback,
        ]
        recv_proc = net.h1.popen(recv_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
        time.sleep(0.1)

        if is_quack:
            proxy_cmd = [
                proxy_bin,
                "--iface", "r1-eth1",
                "--bind", "10.0.2.1:9000",
                "--sender-ip", "10.0.2.10",
                "--receiver-ip", "10.0.1.10",
                "--sender-port", "44330",
                "--receiver-port", "4433",
                "--token", token,
                "--timeout", str(timeout_s + 20),
            ]
            proxy_proc = net.r1.popen(proxy_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
            time.sleep(0.15)

        send_cmd = [
            xfer_bin,
            "--role", "sender",
            "--bind", "10.0.2.10:44330",
            "--peer", "10.0.1.10:4433",
            "--bytes", str(PAYLOAD_BYTES),
            "--timeout", str(timeout_s),
            "--ack-delay-ms", "0",
            "--cubic-rollback", cubic_rollback,
            "--sidekick", "on" if is_quack else "off",
            "--early-retransmit", "on" if is_quack else "off",
            "--pacubic", "on" if is_quack else "off",
            "--ack-reduction", "off",
            "--threshold", "10",
            "--quack-ms", "30",
            "--quack-packets", "0",
            "--feedback", "10.0.2.10:5103",
            "--proxy", "10.0.2.1:9000",
            "--token", token,
        ]
        send_proc = net.h2.popen(send_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))

        try:
            s_out, s_err = send_proc.communicate(timeout=timeout_s + 15)
        except subprocess.TimeoutExpired:
            raise RuntimeError("sidekick_transfer sender timed out")
        if send_proc.returncode != 0:
            raise RuntimeError(f"sender rc={send_proc.returncode}: {s_err.decode(errors='replace')}")

        try:
            r_out, r_err = recv_proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            raise RuntimeError("sidekick_transfer receiver timed out")
        if recv_proc.returncode != 0:
            raise RuntimeError(f"receiver rc={recv_proc.returncode}: {r_err.decode(errors='replace')}")

        sender_json = parse_single_json(s_out.decode(errors="replace"), "sender")
        receiver_json = parse_single_json(r_out.decode(errors="replace"), "receiver")
        if not sender_json.get("verified") or not receiver_json.get("verified"):
            raise RuntimeError("QUIC transfer not verified")
        if sender_json.get("bytes") != PAYLOAD_BYTES or receiver_json.get("bytes") != PAYLOAD_BYTES:
            raise RuntimeError("QUIC byte count mismatch")
        if sender_json.get("sha256") != receiver_json.get("sha256"):
            raise RuntimeError("QUIC SHA-256 mismatch")

        sk_valid = sender_json.get("sidekick", {}).get("valid", 0)
        if is_quack and sk_valid <= 0:
            raise RuntimeError("quack trial had 0 valid quACKs")
        if not is_quack and sk_valid != 0:
            raise RuntimeError("quic E2E trial had non-zero valid quACKs")
        if cubic_rollback == "off" and sender_json.get("audit_heuristic_rollbacks", 0) != 0:
            raise RuntimeError("audit_heuristic_rollbacks != 0 with cubic-rollback=off")

        proxy_json = None
        if is_quack:
            for _ in range(8):
                if proxy_proc.poll() is not None:
                    break
                must(
                    net.h2,
                    f"python3 -c \"import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.sendto(b'SKX1'+bytes.fromhex('{token}'),('10.0.2.1',9000))\"",
                    timeout=5,
                )
                time.sleep(0.1)
            try:
                p_out, p_err = proxy_proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                raise RuntimeError("sidekick_proxy did not exit on SKX1")
            if proxy_proc.returncode != 0:
                raise RuntimeError(f"proxy rc={proxy_proc.returncode}: {p_err.decode(errors='replace')}")
            proxy_json = parse_single_json(p_out.decode(errors="replace"), "proxy")

        return {
            "protocol": proto,
            "loss_pct": loss_pct,
            "trial": trial_idx,
            "cubic_rollback": cubic_rollback,
            "bytes": PAYLOAD_BYTES,
            "elapsed_s": sender_json["seconds"],
            "transfer_s": sender_json.get("transfer_seconds"),
            "goodput_mbps": sender_json["goodput_mbps"],
            "verified": True,
            "sha256": sender_json["sha256"],
            "ack_packets": sender_json.get("ack_packets"),
            "lost_packets": sender_json.get("lost_packets"),
            "early_retransmissions": sender_json.get("early_retransmissions"),
            "audit_heuristic_rollbacks": sender_json.get("audit_heuristic_rollbacks"),
            "near_rtt_ms": sender_json.get("near_rtt_ms"),
            "min_rtt_ms": sender_json.get("min_rtt_ms"),
            "sidekick": sender_json.get("sidekick"),
            "proxy": proxy_json,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    finally:
        terminate_proc(send_proc)
        terminate_proc(recv_proc)
        terminate_proc(proxy_proc)


def get_nat_redirect_pkts(r1):
    out = must(r1, "iptables -t nat -L PREROUTING -v -n -x")
    total = 0
    for line in out.splitlines():
        if "REDIRECT" in line:
            parts = line.split()
            if parts and parts[0].isdigit():
                total += int(parts[0])
    return total


def run_tcp_trial(net, proto, loss_pct, trial_idx, payload_sha):
    redir_before = get_nat_redirect_pkts(net.r1) if proto == "pep" else 0
    resp_path = f"/tmp/fig6_curl_resp_{os.getpid()}.json"
    p = net.h2.popen(
        [
            "curl", "--http1.1", "-sS", "--max-time", "600",
            "--data-binary", f"@{PAYLOAD_PATH}",
            "-o", resp_path,
            "-w", '{"time_total":%{time_total},"time_connect":%{time_connect},"exitcode":%{exitcode},"http_code":%{http_code},"size_upload":%{size_upload}}\n',
            "http://10.0.1.10:8080/upload",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        out, err = p.communicate(timeout=615)
    except subprocess.TimeoutExpired:
        terminate_proc(p)
        raise RuntimeError("curl timed out")
    if p.returncode != 0:
        raise RuntimeError(f"curl rc={p.returncode}: {err.decode(errors='replace')}")
    meta = json.loads(out.decode().strip())
    resp = json.loads(pathlib.Path(resp_path).read_text())
    if meta.get("exitcode") != 0 or meta.get("http_code") != 200:
        raise RuntimeError(f"curl bad status: {meta}")
    if meta.get("size_upload") != PAYLOAD_BYTES or resp.get("bytes") != PAYLOAD_BYTES:
        raise RuntimeError(f"TCP byte count mismatch: meta={meta} resp={resp}")
    if resp.get("sha256") != payload_sha:
        raise RuntimeError("TCP SHA-256 mismatch")
    if proto == "pep":
        redir_after = get_nat_redirect_pkts(net.r1)
        if redir_after <= redir_before:
            raise RuntimeError(f"iptables nat REDIRECT packet count did not increase ({redir_before} -> {redir_after})")
    elapsed = float(meta["time_total"])
    return {
        "protocol": proto,
        "loss_pct": loss_pct,
        "trial": trial_idx,
        "cubic_rollback": "kernel",
        "bytes": PAYLOAD_BYTES,
        "elapsed_s": elapsed,
        "transfer_s": elapsed - float(meta.get("time_connect", 0.0)),
        "goodput_mbps": (PAYLOAD_BYTES * 8.0) / elapsed / 1e6,
        "verified": True,
        "sha256": payload_sha,
        "time_connect_s": float(meta.get("time_connect", 0.0)),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--protocols", default="quack,pep,quic,tcp")
    p.add_argument("--trials", type=int, default=10)
    p.add_argument("--losses", default="", help="Comma-separated loss%% override for all selected protocols")
    p.add_argument("--cubic-rollback", choices=["on", "off"], default="off")
    p.add_argument("--output", type=pathlib.Path, required=True)
    p.add_argument("--resume", action="store_true")
    a = p.parse_args()

    if os.geteuid() != 0:
        p.error("must run as root inside privileged container")
    setLogLevel("warning")

    out_dir = a.output.resolve()
    if out_dir.exists() and not a.resume:
        p.error(f"{out_dir} exists; pass --resume or choose a new output directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "tc_snapshots").mkdir(exist_ok=True)

    payload_sha = ensure_payload()
    trials_path = out_dir / "trials.jsonl"
    failures_path = out_dir / "failures.jsonl"

    completed = set()
    if trials_path.exists():
        for line in trials_path.read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            completed.add((r["protocol"], round(float(r["loss_pct"]), 4), int(r["trial"])))

    env_info = {
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "git_branch": cmd_out(["git", "--no-pager", "branch", "--show-current"], cwd=ROOT).strip(),
        "git_head": cmd_out(["git", "--no-pager", "rev-parse", "HEAD"], cwd=ROOT).strip(),
        "git_diff_sha256": hashlib.sha256(cmd_out(["git", "--no-pager", "diff", "a4ac85642eca40e45cc6e0cfd916d55b81537e2c"], cwd=ROOT).encode()).hexdigest(),
        "rustc": cmd_out(["rustc", "-Vv"], cwd=ROOT).strip(),
        "kernel": cmd_out(["uname", "-a"]).strip(),
        "tcp_congestion_control": pathlib.Path("/proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
        "tc_version": cmd_out(["tc", "-V"]).strip(),
        "curl_version": cmd_out(["curl", "--version"]).splitlines()[0].strip(),
        "tcp_pep_path": str(EXP_DIR / "tcp_pep"),
        "tcp_pep_mode": "iptables_nat_redirect_so_original_dst_c_relay",
        "payload_bytes": PAYLOAD_BYTES,
        "payload_sha256": payload_sha,
        "binary_sha256": {
            "sidekick_transfer": hashlib.sha256((BIN / "sidekick_transfer").read_bytes()).hexdigest(),
            "sidekick_proxy": hashlib.sha256((BIN / "sidekick_proxy").read_bytes()).hexdigest(),
            "tcp_pep": hashlib.sha256((EXP_DIR / "tcp_pep").read_bytes()).hexdigest(),
        },
        "cubic_rollback": a.cubic_rollback,
        "trials_per_point": a.trials,
        "protocols": a.protocols.split(","),
    }
    if not (out_dir / "environment.json").exists():
        save_json(out_dir / "environment.json", env_info)

    protocols = [x.strip() for x in a.protocols.split(",") if x.strip()]
    override_losses = [float(x) for x in a.losses.split(",") if x.strip()] if a.losses else None

    for proto in protocols:
        losses = override_losses if override_losses is not None else TARGET_LOSSES[proto]
        for loss_pct in losses:
            missing = [t for t in range(a.trials) if (proto, round(loss_pct, 4), t) not in completed]
            if not missing:
                continue

            loss_tag = f"{loss_pct:.2f}".replace(".", "p")
            print(f"[BLOCK] proto={proto} loss={loss_pct}% missing={missing}", flush=True)
            with Fig6Network(loss_pct) as net:
                tc_before = net.snapshot_tc()
                save_json(out_dir / "tc_snapshots" / f"{proto}_loss{loss_tag}_before.json", tc_before)

                if proto == "quic" and loss_pct == 0.0 and not (out_dir / "ping_calibration.json").exists():
                    ping_near = must(net.h2, "ping -c 10 -i 0.05 10.0.2.1")
                    ping_e2e = must(net.h2, "ping -c 10 -i 0.1 10.0.1.10")
                    ethtool_out = must(net.h2, "ethtool -k h2-eth0")
                    save_json(out_dir / "ping_calibration.json", {
                        "ping_near": ping_near,
                        "ping_e2e": ping_e2e,
                        "ethtool_h2_eth0": ethtool_out,
                    })

                srv_proc = None
                pep_proc = None
                pep_log_f = None
                try:
                    if proto in ("tcp", "pep"):
                        srv_proc = net.h1.popen(
                            ["python3", str(EXP_DIR / "http1_receiver.py"), "8080"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        )
                        ready = False
                        for _ in range(50):
                            rc_p = net.h2.popen(
                                ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "http://10.0.1.10:8080/"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            )
                            o, _ = rc_p.communicate(timeout=5)
                            if o.decode().strip() == "200":
                                ready = True
                                break
                            time.sleep(0.1)
                        if not ready:
                            raise RuntimeError("http1_receiver did not start")

                    if proto == "pep":
                        must(net.r1, "iptables -t nat -F")
                        must(net.r1, "iptables -t nat -A PREROUTING -i r1-eth1 -p tcp --dport 8080 -j REDIRECT --to-port 5000")
                        pep_log_f = (out_dir / f"pep_{loss_tag}.log").open("w")
                        pep_proc = net.r1.popen([str(EXP_DIR / "tcp_pep"), "5000"], stdout=pep_log_f, stderr=subprocess.STDOUT)
                        time.sleep(0.25)
                        if pep_proc.poll() is not None:
                            raise RuntimeError(f"tcp_pep exited early: {pep_proc.returncode}")

                    for t in missing:
                        ok = False
                        last_err = None
                        for attempt in range(3):
                            try:
                                if proto in ("quic", "quack"):
                                    res = run_quic_trial(net, proto, loss_pct, t, a.cubic_rollback)
                                else:
                                    res = run_tcp_trial(net, proto, loss_pct, t, payload_sha)
                                res["attempt"] = attempt
                                append_jsonl(trials_path, res)
                                completed.add((proto, round(loss_pct, 4), t))
                                print(
                                    f"  PASS {proto} loss={loss_pct}% trial={t} "
                                    f"goodput={res['goodput_mbps']:.3f} Mbps elapsed={res['elapsed_s']:.2f}s"
                                    + (f" valid={res['sidekick']['valid']} resets={res['sidekick']['resets']} early={res['sidekick']['early_lost']}" if proto == "quack" else ""),
                                    flush=True,
                                )
                                ok = True
                                break
                            except Exception as exc:
                                last_err = str(exc)
                                append_jsonl(failures_path, {
                                    "protocol": proto,
                                    "loss_pct": loss_pct,
                                    "trial": t,
                                    "attempt": attempt,
                                    "error": last_err,
                                    "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                })
                                print(f"  RETRY {proto} loss={loss_pct}% trial={t} attempt={attempt} err={last_err}", flush=True)
                                time.sleep(0.5)
                        if not ok:
                            raise RuntimeError(f"trial failed after 3 attempts: {proto} loss={loss_pct}% trial={t}: {last_err}")
                finally:
                    terminate_proc(pep_proc)
                    terminate_proc(srv_proc)
                    if pep_log_f is not None:
                        pep_log_f.close()

                tc_after = net.snapshot_tc()
                save_json(out_dir / "tc_snapshots" / f"{proto}_loss{loss_tag}_after.json", tc_after)

    total_expected = sum(len(override_losses if override_losses is not None else TARGET_LOSSES[pr]) * a.trials for pr in protocols)
    save_json(out_dir / "completed.json", {
        "status": "passed",
        "completed_trials": len(completed),
        "expected_trials": total_expected,
        "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    print(f"FIG6_RUN_COMPLETE completed={len(completed)}/{total_expected}", flush=True)


if __name__ == "__main__":
    main()
