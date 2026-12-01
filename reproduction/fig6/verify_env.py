#!/usr/bin/env python3
import hashlib
import json
import os
import pathlib
import subprocess
import time
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.net import Mininet

os.environ.setdefault("SHELL", "/bin/bash")


def must(host, cmd):
    p = host.popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate(timeout=30)
    if p.returncode != 0:
        raise RuntimeError(f"cmd failed ({p.returncode}): {cmd}\n{out.decode()}\n{err.decode()}")
    return out.decode()


def build_net(loss2_pct):
    net = Mininet(controller=None, link=TCLink)
    h1 = net.addHost("h1", ip="10.0.1.10/24", mac="00:00:00:00:00:01")
    h2 = net.addHost("h2", ip="10.0.2.10/24", mac="00:00:00:00:00:02")
    r1 = net.addHost("r1")
    net.addLink(r1, h1)
    net.addLink(r1, h2)
    net.build()

    must(r1, "ifconfig r1-eth0 0")
    must(r1, "ifconfig r1-eth1 0")
    must(r1, "ifconfig r1-eth0 hw ether 00:00:00:00:01:01")
    must(r1, "ifconfig r1-eth1 hw ether 00:00:00:00:01:02")
    must(r1, "ip addr add 10.0.1.1/24 brd + dev r1-eth0")
    must(r1, "ip addr add 10.0.2.1/24 brd + dev r1-eth1")
    must(r1, "sysctl -w net.ipv4.ip_forward=1")
    must(h1, "ip route add default via 10.0.1.1")
    must(h2, "ip route add default via 10.0.2.1")

    delay1, delay2 = 25, 1
    bw1, bw2 = 10, 100
    loss1 = 0
    rtt_ms = 2 * (delay1 + delay2)
    bdp = int(rtt_ms * min(bw1, bw2) * 1_000_000 / 1000 / 8)
    assert bdp == 65000, bdp

    for host, iface, loss, delay, bw in [
        (h1, "h1-eth0", loss1, delay1, bw1),
        (r1, "r1-eth0", loss1, delay1, bw1),
        (r1, "r1-eth1", loss2_pct, delay2, bw2),
        (h2, "h2-eth0", loss2_pct, delay2, bw2),
    ]:
        must(host, f"tc qdisc add dev {iface} root handle 2: netem loss {loss}% delay {delay}ms")
        must(host, f"tc qdisc add dev {iface} parent 2: handle 3: htb default 10")
        must(host, f"tc class add dev {iface} parent 3: classid 3:10 htb rate {bw}Mbit")
        must(host, f"tc qdisc add dev {iface} parent 3:10 handle 11: red limit {bdp*4} avpkt 1000 adaptive harddrop bandwidth {bw}Mbit")
    return net, h1, r1, h2


def run_curl(h2, payload_path, expected_sha):
    resp_path = "/tmp/verify_curl_resp.json"
    p = h2.popen(
        [
            "curl", "--http1.1", "-sS", "--max-time", "120",
            "--data-binary", f"@{payload_path}",
            "-o", resp_path,
            "-w", '{"time_total":%{time_total},"exitcode":%{exitcode},"http_code":%{http_code},"size_upload":%{size_upload}}\n',
            "http://10.0.1.10:8080/upload",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    out, err = p.communicate(timeout=130)
    if p.returncode != 0:
        raise RuntimeError(f"curl failed: {p.returncode} {err.decode()}")
    meta = json.loads(out.decode().strip())
    resp = json.loads(pathlib.Path(resp_path).read_text())
    assert meta["exitcode"] == 0 and meta["http_code"] == 200
    assert meta["size_upload"] == 10_000_000 and resp["bytes"] == 10_000_000
    assert resp["sha256"] == expected_sha, (resp["sha256"], expected_sha)
    return 80.0 / meta["time_total"], meta["time_total"]


def main():
    setLogLevel("warning")
    payload = pathlib.Path("/tmp/verify_payload_10MB.bin")
    if not payload.exists():
        rng = os.urandom(10_000_000)
        payload.write_bytes(rng)
    expected_sha = hashlib.sha256(payload.read_bytes()).hexdigest()

    # 1. 0% loss: ping, tc, ethtool, and TCP+PEP
    net = h1 = r1 = h2 = None
    try:
        net, h1, r1, h2 = build_net(0)
        print("=== PING NEAR (h2->r1 10.0.2.1) ===")
        print(must(h2, "ping -c 10 -i 0.05 10.0.2.1").strip())
        print("=== PING E2E (h2->h1 10.0.1.10) ===")
        print(must(h2, "ping -c 10 -i 0.1 10.0.1.10").strip())
        print("=== TC QDISC h2-eth0 & r1-eth0 ===")
        print(must(h2, "tc -s qdisc show dev h2-eth0").strip())
        print(must(r1, "tc -s qdisc show dev r1-eth0").strip())
        print("=== ETHTOOL & CC ===")
        print(must(h2, "ethtool -k h2-eth0 | grep -E 'tcp-segmentation-offload|generic-segmentation-offload'").strip())
        print("tcp_cc:", pathlib.Path("/proc/sys/net/ipv4/tcp_congestion_control").read_text().strip())

        srv = h1.popen(["python3", "/work/fig6_experiment/http1_receiver.py", "8080"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(50):
            r = h2.popen(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "http://10.0.1.10:8080/"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, _ = r.communicate(timeout=5)
            if out.decode().strip() == "200":
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("http1_receiver did not become ready")

        must(r1, "iptables -t nat -F")
        must(r1, "iptables -t nat -A PREROUTING -i r1-eth1 -p tcp --dport 8080 -j REDIRECT --to-port 5000")
        pep_log = open("/tmp/verify_tcp_pep_0p.log", "w")
        pep = r1.popen(["/work/fig6_experiment/tcp_pep", "5000"], stdout=pep_log, stderr=subprocess.STDOUT)
        time.sleep(0.3)
        mbps_pep0, t0 = run_curl(h2, payload, expected_sha)
        print(f"PEP_0PCT_MBPS={mbps_pep0:.3f} elapsed={t0:.3f}s")
        pep.terminate()
        pep.wait(timeout=5)
        pep_log.close()
        log0 = pathlib.Path("/tmp/verify_tcp_pep_0p.log").read_text()
        print("TCP_PEP_0P_LOG:", log0.strip())
        assert "c2s=10000" in log0 or "c2s=10001" in log0 or "c2s=10" in log0
        assert "PEP_CONN" in log0
        srv.terminate()
        srv.wait(timeout=5)
    finally:
        if net is not None:
            net.stop()
        subprocess.run(["mn", "-c"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 2. 2% loss: TCP+PEP vs TCP E2E
    net = h1 = r1 = h2 = None
    try:
        net, h1, r1, h2 = build_net(2.0)
        srv = h1.popen(["python3", "/work/fig6_experiment/http1_receiver.py", "8080"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(50):
            r = h2.popen(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "http://10.0.1.10:8080/"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, _ = r.communicate(timeout=5)
            if out.decode().strip() == "200":
                break
            time.sleep(0.1)
        must(r1, "iptables -t nat -F")
        must(r1, "iptables -t nat -A PREROUTING -i r1-eth1 -p tcp --dport 8080 -j REDIRECT --to-port 5000")
        pep_log = open("/tmp/verify_tcp_pep_2p.log", "w")
        pep = r1.popen(["/work/fig6_experiment/tcp_pep", "5000"], stdout=pep_log, stderr=subprocess.STDOUT)
        time.sleep(0.3)
        mbps_pep2, t2 = run_curl(h2, payload, expected_sha)
        print(f"PEP_2PCT_MBPS={mbps_pep2:.3f} elapsed={t2:.3f}s")
        pep.terminate()
        pep.wait(timeout=5)
        pep_log.close()
        log2 = pathlib.Path("/tmp/verify_tcp_pep_2p.log").read_text()
        print("TCP_PEP_2P_LOG:", log2.strip())
        assert "PEP_CONN" in log2
        must(r1, "iptables -t nat -F")
        mbps_tcp2, t2e = run_curl(h2, payload, expected_sha)
        print(f"TCP_E2E_2PCT_MBPS={mbps_tcp2:.3f} elapsed={t2e:.3f}s")
        assert 8.0 <= mbps_pep0 <= 9.8, mbps_pep0
        assert 7.5 <= mbps_pep2 <= 9.8, mbps_pep2
        assert 1.5 <= mbps_tcp2 <= 3.0, mbps_tcp2
        srv.terminate()
        srv.wait(timeout=5)
    finally:
        if net is not None:
            net.stop()
        subprocess.run(["mn", "-c"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("VERIFY_ENV_PASSED")


if __name__ == "__main__":
    main()
