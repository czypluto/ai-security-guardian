"""Quick local security reports used by the desktop UI / HTTP API.

纯函数：输入 controller（或 state dict），输出可直接展示的纯文本报告。
不依赖 PyQt、不调用 LLM —— LLM 驱动的「安全报告 / 修复建议」由
``api_server.GuardianBridge.quick_stream`` 在需要时再交给 AgentCore。
"""
from __future__ import annotations

from datetime import datetime


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def quick_scan_report(controller) -> str:
    """快速扫描：汇总 controller 当前状态，不触发额外扫描。"""
    state = controller.get_state()
    sec_level = state.get("sec_level", "safe")
    fw = state.get("firewall_on", True)
    av = state.get("defender_on", True)
    threats = state.get("threat_count", 0)
    suspicious = state.get("suspicious_ips", 0)
    conns = state.get("active_connections", 0)
    cpu = state.get("cpu_usage", 0)
    mem = state.get("mem_usage", 0)

    lines = [
        f"快速扫描 · {_ts()}",
        f"安全等级  { {'safe': '安全', 'warning': '警告', 'danger': '危险'}.get(sec_level, sec_level) }",
        f"防火墙    {'开启' if fw else '关闭'}",
        f"防病毒    {'运行中' if av else '未运行'}",
        f"活跃威胁  {threats}",
        f"连接      {conns}（可疑 IP {suspicious}）",
        f"资源      CPU {cpu:.1f}% · 内存 {mem:.1f}%",
    ]
    msgs = state.get("messages") or []
    if msgs:
        lines.append("")
        lines.append("最近事件")
        lines.extend(f"  {m}" for m in msgs[-3:])

    if sec_level == "safe" and fw and av:
        lines.append("")
        lines.append("系统状态良好。")
    elif sec_level == "danger":
        lines.append("")
        lines.append("发现严重威胁，建议立即处理。")
    else:
        lines.append("")
        lines.append("存在需要注意的问题。")
    return "\n".join(lines)


def virus_check_report(controller) -> str:
    """病毒检测：Defender 状态 + 可疑进程。"""
    lines = [f"病毒检测 · {_ts()}"]
    defender_on = True
    try:
        fw_result = controller.firewall.check()
        defender_on = fw_result.get("defender_on", True)
        details = fw_result.get("defender_details") or {}
        lines.append(f"Windows Defender  {'运行中' if defender_on else '未运行'}")
        if details:
            lines.append(
                "  实时保护 {} · 行为监控 {} · 反间谍 {}".format(
                    "开" if details.get("RealTimeProtectionEnabled") else "关",
                    "开" if details.get("BehaviorMonitorEnabled") else "关",
                    "开" if details.get("AntispywareEnabled") else "关",
                )
            )
    except Exception as e:  # noqa: BLE001 - 报告要尽量产出
        lines.append(f"Windows Defender  检查失败: {e}")

    suspicious_count = 0
    try:
        proc_result = controller.process.scan()
        suspicious_count = proc_result.get("suspicious_count", 0)
        suspicious_details = proc_result.get("suspicious_details", [])
        lines.append(f"可疑进程  {suspicious_count}")
        for detail in suspicious_details[:5]:
            lines.append(
                f"  PID {detail.get('pid', '?')} {detail.get('name', '?')} — {detail.get('reason', '')}"
            )
        high_cpu = proc_result.get("high_cpu_details", [])
        if high_cpu:
            threshold = getattr(controller.process, "cpu_threshold", "?")
            lines.append(f"高 CPU 进程 (>{threshold}%)")
            for p in high_cpu[:3]:
                lines.append(f"  PID {p['pid']} {p['name']} CPU {p['cpu']}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"进程扫描失败: {e}")

    if not defender_on:
        lines.append("")
        lines.append("建议立即开启 Windows Defender 实时保护。")
    elif suspicious_count > 0:
        lines.append("")
        lines.append(f"发现 {suspicious_count} 个可疑进程，建议进一步调查。")
    return "\n".join(lines)


def vuln_check_report(controller) -> str:
    """漏洞检查：防火墙配置 + 监听端口 + 活跃连接。"""
    lines = [f"漏洞检查 · {_ts()}"]
    firewall_on = True
    try:
        fw_result = controller.firewall.check()
        firewall_on = fw_result.get("firewall_on", True)
        profiles = fw_result.get("firewall_profiles") or {}
        lines.append(f"Windows 防火墙  {'开启' if firewall_on else '关闭'}")
        for profile, enabled in profiles.items():
            lines.append(f"  {profile}  {'开启' if enabled else '关闭'}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"防火墙检查失败: {e}")

    unusual_ports: list = []
    try:
        listen_ports = controller.network.get_listening_ports()
        lines.append(f"监听端口  {len(listen_ports)}")
        standard_ports = {80, 443, 22, 3389, 135, 139, 445, 5040, 8080, 8443}
        unusual_ports = [p for p in listen_ports if p not in standard_ports]
        if unusual_ports:
            lines.append("  非标准端口  " + ", ".join(map(str, unusual_ports[:10])))
        if len(listen_ports) > 20:
            lines.append("  开放端口较多，建议审查不必要的服务。")
    except Exception as e:  # noqa: BLE001
        lines.append(f"端口扫描失败: {e}")

    try:
        state = controller.get_state()
        active_conns = state.get("active_connections", 0)
        suspicious_ips = state.get("suspicious_ips", 0)
        lines.append(f"网络连接  {active_conns}（可疑 IP {suspicious_ips}）")
    except Exception:  # noqa: BLE001
        pass

    lines.append("")
    lines.append("加固建议")
    if not firewall_on:
        lines.append("  1. 开启 Windows 防火墙")
    if len(unusual_ports) > 5:
        lines.append("  2. 审查非标准端口，关闭不必要的服务")
    lines.append("  3. 安装最新的 Windows 安全更新")
    lines.append("  4. 定期检查防火墙入站规则")
    return "\n".join(lines)


def security_report_preface(state: dict) -> str:
    fw = state.get("firewall_on", True)
    av = state.get("defender_on", True)
    level = {"safe": "安全", "warning": "警告", "danger": "危险"}.get(
        state.get("sec_level", "safe"), state.get("sec_level", "safe"))
    return (
        f"安全状态 {level} · "
        f"威胁 {state.get('threat_count', 0)} · "
        f"CPU {state.get('cpu_usage', 0):.1f}% · "
        f"内存 {state.get('mem_usage', 0):.1f}%\n"
        f"防火墙 {'开启' if fw else '关闭'} · Defender {'开启' if av else '关闭'}"
    )


SECURITY_REPORT_PROMPT = (
    "请委派相关子智能体获取实时数据，然后生成一份简洁的安全分析报告（100字以内）：\n"
    "先检查网络、防护状态和系统资源，再给出 1) 总体评价 2) 主要风险 3) 优先处理事项"
)


def collect_issues(state: dict) -> list[str]:
    issues: list[str] = []
    if not state.get("firewall_on", True):
        issues.append("防火墙已关闭")
    if not state.get("defender_on", True):
        issues.append("Windows Defender 未运行")
    if state.get("threat_count", 0) > 0:
        issues.append(f"发现 {state.get('threat_count')} 个活跃威胁")
    if state.get("suspicious_ips", 0) > 0:
        issues.append(f"发现 {state.get('suspicious_ips')} 个可疑 IP 连接")
    if state.get("cpu_usage", 0) > 80:
        issues.append(f"CPU 使用率过高 ({state.get('cpu_usage', 0):.0f}%)")
    return issues


NO_ISSUES_ADVICE = (
    "当前系统状态良好，未发现需要修复的问题。\n\n"
    "日常安全建议\n"
    "  保持 Windows 和软件更新\n"
    "  定期运行 Windows Defender 全盘扫描\n"
    "  谨慎下载和运行未知来源的程序\n"
    "  定期备份重要数据"
)


def fix_advice_prompt(issues: list[str]) -> str:
    issues_text = "\n".join(f"  - {i}" for i in issues)
    return (
        f"用户的系统存在以下安全问题：\n{issues_text}\n\n"
        "请委派相关子智能体验证问题严重性，并给出具体可操作的修复建议。"
    )


def local_fix_advice(state: dict) -> str:
    lines = ["修复建议"]
    if not state.get("firewall_on", True):
        lines.append("  开启防火墙：设置 → 安全中心 → 防火墙")
    if not state.get("defender_on", True):
        lines.append("  开启 Defender：安全中心 → 病毒防护")
    if len(lines) == 1:
        lines.append("  当前未发现需要立即修复的配置问题。")
    return "\n".join(lines)
